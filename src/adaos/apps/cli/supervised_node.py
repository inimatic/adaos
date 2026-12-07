"""Local, authenticated control of the same Supervisor in dev and prod."""

from __future__ import annotations

import os
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlparse

import requests

from adaos.apps.cli.active_control import resolve_control_token
from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource, same_node_source_profile
from adaos.services.node_config import load_config
from adaos.services.runtime_paths import current_base_dir, current_logs_dir
from adaos.services.runtime_topology import (
    is_loopback_http_url, supervisor_host_from_env, supervisor_port_from_env,
)


def checkout_source() -> CheckoutRuntimeSource:
    # Resolve the imported source, not an old slot selector or the shell cwd.
    root = Path(__file__).resolve().parents[4]
    return CheckoutRuntimeSource.resolve(root, sys.executable)


def _same_path(left: Any, right: Any) -> bool:
    return bool(left and right and Path(left).resolve() == Path(right).resolve())


def _bind_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
        return True
    except OSError:
        return False


class LocalSupervisor:
    def __init__(self, *, token: str | None = None) -> None:
        host = supervisor_host_from_env()
        self.url = f"http://{host}:{supervisor_port_from_env()}"
        if not is_loopback_http_url(self.url):
            raise RuntimeError("local Supervisor control requires a loopback endpoint")
        self.base = current_base_dir().resolve()
        conf = load_config()
        self.identity = {key: str(getattr(conf, key, "") or "") for key in ("node_id", "subnet_id")}
        # The local control token never appears in a process argument or receipt.
        self.token = resolve_control_token(explicit=token)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"X-AdaOS-Token": self.token})

    def _status(self) -> dict[str, Any] | None:
        try:
            response = self.session.get(self.url + "/api/supervisor/status", timeout=2.0, allow_redirects=False)
        except requests.ConnectionError:
            return None
        except requests.RequestException:
            raise RuntimeError("Supervisor control endpoint did not respond") from None
        if response.status_code != 200:
            raise RuntimeError(f"Supervisor control rejected status ({response.status_code})")
        try:
            status = response.json()
        except ValueError:
            raise RuntimeError("Supervisor control returned an invalid status") from None
        profile = status.get("source_profile") if isinstance(status, dict) else None
        if (not isinstance(profile, dict) or not _same_path(profile.get("base_dir"), self.base)
                or any(profile.get(key) != value for key, value in self.identity.items())):
            raise RuntimeError("Supervisor belongs to a different or unverified node")
        return status

    def _verify_source(
        self, status: dict[str, Any], *, source: CheckoutRuntimeSource | None, host: str, port: int,
    ) -> None:
        profile = status["source_profile"]
        if source:
            checkout = profile.get("checkout") or {}
            correct = (profile.get("mode") == "checkout"
                       and _same_path(checkout.get("repo_root"), source.repo_root)
                       and _same_path(checkout.get("python"), source.python))
        else:
            correct = profile.get("mode") == "managed_slot"
        if not correct:
            raise RuntimeError("Supervisor source differs; stop its owner before changing profiles")
        # A/B may intentionally serve on another slot's port. A checkout has
        # exactly the endpoint selected at Supervisor launch.
        if source:
            endpoint = urlparse(str(status.get("runtime_url") or ""))
            expected_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
            if endpoint.port != port or endpoint.hostname != expected_host:
                raise RuntimeError("Supervisor checkout endpoint differs")

    def _has_recovery_receipt(self, source: CheckoutRuntimeSource | None) -> bool:
        try:
            receipt = json.loads((self.base / "state/supervisor/runtime.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        expected = {"mode": "checkout" if source else "managed_slot", "base_dir": str(self.base),
                    **self.identity, "checkout": source.identity() if source else None}
        return bool(receipt.get("desired_running") and receipt.get("runtime_instance_id")
                    and same_node_source_profile(expected, receipt.get("source_profile")))

    def _post(self, path: str, reason: str) -> None:
        try:
            response = self.session.post(
                self.url + "/api/supervisor/" + path,
                json={"reason": reason}, timeout=180.0, allow_redirects=False,
            )
        except requests.RequestException:
            raise RuntimeError("Supervisor operation has no confirmed result; check its status before retrying") from None
        if response.status_code != 200:
            try:
                detail = response.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            raise RuntimeError(f"Supervisor rejected {path} ({response.status_code}): {detail or 'unavailable'}")

    def _wait_ready(self, *, old_instance: str | None = None, process: Any = None) -> dict[str, Any]:
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                raise RuntimeError("Supervisor exited during startup; inspect its log")
            status = self._status()
            if status is not None:
                if (status.get("runtime_state") == "ready" and status.get("managed_matches_source") is True
                        and status.get("runtime_instance_id")
                        and status.get("runtime_instance_id") != old_instance):
                    return status
                if not status.get("desired_running"):
                    raise RuntimeError("Supervisor did not start the runtime; inspect its status")
            time.sleep(0.5)
        raise RuntimeError("Supervisor readiness deadline exceeded; inspect its status")

    def start(
        self, *, source: CheckoutRuntimeSource | None, host: str, port: int, foreground: bool = False,
    ) -> dict[str, Any]:
        status = self._status()
        if status is not None:
            self._verify_source(status, source=source, host=host, port=port)
            if foreground:
                raise RuntimeError("Supervisor already running; use adaos restart or adaos stop")
            self._post("node/start", "cli.node.start")
            return self._wait_ready()

        # No automatic takeover, alternate-port discovery, or killing by a
        # command-line substring. Migration of an old owner is explicit.
        if not _bind_free(host, port) and not self._has_recovery_receipt(source):
            from adaos.apps.cli.commands.api import _api_bind_diagnostic_snapshot, _write_api_bind_diagnostic
            diagnostic = _write_api_bind_diagnostic(_api_bind_diagnostic_snapshot(host, port))
            raise RuntimeError(f"Runtime endpoint is unavailable without a verified Supervisor; diagnostic={diagnostic}")
        if not _bind_free(supervisor_host_from_env(), supervisor_port_from_env()):
            raise RuntimeError("Supervisor endpoint is occupied")
        env = os.environ.copy()
        env.update({"ADAOS_BASE_DIR": str(self.base), "ADAOS_TOKEN": self.token,
                    "ADAOS_SUPERVISOR_ENABLED": "1", "ADAOS_SUPERVISOR_URL": self.url})
        argv = [sys.executable, "-m", "adaos.apps.supervisor", "--host", host, "--port", str(port), "--start-node"]
        cwd = Path.cwd()
        if source:
            env = source.environment(env)
            env["ADAOS_REALTIME_CODE_UPGRADE_POLICY"] = "maintenance"
            argv[0] = str(source.python)
            argv.extend(["--checkout", str(source.repo_root), "--checkout-python", str(source.python)])
            cwd = source.repo_root
        else:
            env["ADAOS_SUPERVISOR_SOURCE_MODE"] = "managed_slot"
        if foreground:
            # Same Supervisor, just an attached console (useful on a stand).
            result = subprocess.run(argv, cwd=cwd, env=env, check=False)
            if result.returncode:
                raise RuntimeError(f"Supervisor exited ({result.returncode})")
            return {"runtime_state": "stopped", "runtime_url": self.url}
        log = current_logs_dir() / "core" / "supervisor-cli.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
        with log.open("ab") as stream:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt", creationflags=flags,
            )
        status = self._wait_ready(process=process)
        self._verify_source(status, source=source, host=host, port=port)
        return status

    def restart(self) -> dict[str, Any]:
        status = self._status()
        if status is None:
            raise RuntimeError("No verified Supervisor; use adaos start or recover its autostart service")
        self._post("runtime/restart", "cli.runtime.restart")
        return self._wait_ready(old_instance=status.get("runtime_instance_id"))

    def stop(self) -> dict[str, Any]:
        status = self._status()
        if status is None:
            raise RuntimeError("No verified Supervisor; refusing process takeover")
        self._post("node/stop", "cli.node.stop")
        status = self._status()
        sidecar = ((status or {}).get("sidecar") or {}).get("process") or {}
        if (status is None or status.get("desired_running") or status.get("managed_alive")
                or sidecar.get("managed_alive") or sidecar.get("listener_running")):
            raise RuntimeError("Full-node stop not confirmed")
        return status
