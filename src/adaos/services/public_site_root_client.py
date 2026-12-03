"""Node-side transport. It never imports a provider adapter or operator secret."""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
import time
from typing import Any, Mapping
import uuid

from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.public_site_delivery import build_delivery_bundle
from adaos.services.release_secret_scan import assert_release_tree_secret_free

# Base64 plus the authenticated forwarding envelope stays below 32 KiB.
CHUNK_BYTES = 16 * 1024
_AVAILABILITY: dict[str, tuple[float, dict[str, Any]]] = {}
_LOG = logging.getLogger(__name__)
_READ_ACTIONS = frozenset({"health", "status", "site_status", "release_list", "release_publish_status"})
_TRANSIENT_STATUS = frozenset({0, 408, 500, 502, 503, 504})
# One SDK status read has 30 seconds for local state and several Root
# observations. A provider-sized RPC deadline would outlive that caller.
_STATUS_OBSERVATION_TIMEOUT = 5.0


class RootPublicationTransportError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class RootPublicationDelivery:
    def __init__(self, http: Any):
        self.http = http
        self.authoring: dict[str, Any] = {}

    def bind_authoring(self, active: Mapping[str, Any], **identity: str) -> None:
        self.authoring = {**identity, **{k: active[k] for k in ("site_id", "project_id", "revision_id", "source_digest") if k in active}}

    def _call(self, action: str, arguments: Mapping[str, Any], *, timeout: float = 120) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        readonly = action in _READ_ACTIONS or (action == "domain" and arguments.get("command") == "status")
        for attempt in range(2 if readonly else 1):
            try:
                payload = self.http.request("POST", "/v1/public-sites/rpc",
                    json={"action": action, "arguments": dict(arguments)},
                    timeout=max(0.001, deadline-time.monotonic()))
                break
            except RuntimeError as exc:
                status = getattr(exc, "status_code", 0)
                retry = readonly and attempt == 0 and status in _TRANSIENT_STATUS and deadline-time.monotonic() > 0.15
                _LOG.warning("Root publication RPC failed action=%s status=%s error_type=%s cause_type=%s retry=%s",
                    action, status, type(exc).__name__, type(exc.__cause__).__name__ if exc.__cause__ else "", retry)
                if retry:
                    time.sleep(0.15)
                    continue
                if status == 0 or status >= 500:
                    _AVAILABILITY[str(self.http.base_url)] = (time.monotonic()+20,
                        {"status": "root_publication_delivery_unavailable", "message": "Infrastructure Root publication service could not be reached."})
                raise
        if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("result"), dict):
            raise RootPublicationTransportError(str((payload or {}).get("error") or "invalid_root_response"), "Root publication response is invalid.")
        key = str(self.http.base_url)
        cached = _AVAILABILITY.get(key)
        if action in {"prepare", "publish"}:
            # An acknowledged operation is already a fresh observation. Do not
            # replace its confirmed result with a second, fallible health RPC.
            _AVAILABILITY[key] = (time.monotonic()+20, {"status": "available", "message": ""})
        elif cached and cached[1].get("status") != "available":
            _AVAILABILITY.pop(key, None)
        return payload["result"]

    def availability(self) -> dict[str, Any]:
        key = str(self.http.base_url)
        cached = _AVAILABILITY.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        return self.refresh_availability()

    def refresh_availability(self) -> dict[str, Any]:
        """A user status refresh must observe Root, including after a cached failure."""
        key = str(self.http.base_url)
        try:
            health = self._call("health", {}, timeout=_STATUS_OBSERVATION_TIMEOUT)
            value = {"status": "available" if health.get("ready") else "root_publication_delivery_unavailable",
                     "message": "" if health.get("ready") else "Infrastructure Root publication service is not configured."}
        except Exception:
            value = {"status": "root_publication_delivery_unavailable", "message": "Infrastructure Root publication service could not be reached."}
        _AVAILABILITY[key] = (time.monotonic()+20, value)
        return value

    def site_status(self, site_id: str) -> dict[str, Any]:
        return self._call("site_status", {"site_id": site_id}, timeout=_STATUS_OBSERVATION_TIMEOUT)

    def operation_status(self, workspace: Path) -> dict[str, Any] | None:
        path = workspace/"root-operation.json"
        if not path.is_file():
            return None
        identity = json.loads(path.read_text("utf-8"))
        return self._call("status", {"operation_id": identity["operation_id"]}, timeout=_STATUS_OBSERVATION_TIMEOUT)

    def prepare(self, *, site_dir: Path, workspace: Path, platform_path: str, environment: str = "prod") -> dict[str, Any]:
        session = getattr(self.http, "session", None)
        if callable(session):
            # Large media needs hundreds of bounded RPC chunks. Reuse the
            # admitted Hub connection and its TLS identity for this one upload.
            with session(timeout=550) as connection:
                transport = RootPublicationDelivery(connection)
                transport.authoring = dict(self.authoring)
                return transport._prepare(site_dir=site_dir, workspace=workspace,
                    platform_path=platform_path, environment=environment)
        return self._prepare(site_dir=site_dir, workspace=workspace,
            platform_path=platform_path, environment=environment)

    def _prepare(self, *, site_dir: Path, workspace: Path, platform_path: str, environment: str, retain_only: bool = False) -> dict[str, Any]:
        assert_release_tree_secret_free(site_dir)
        bundle = build_delivery_bundle(site_dir)
        workspace.mkdir(parents=True, exist_ok=True)
        binding = workspace / "root-operation.json"
        if binding.is_file():
            identity = json.loads(binding.read_text("utf-8"))
            if identity["bundle_digest"] != bundle.manifest["bundle_digest"]:
                raise ValueError("Root publication upload is bound to another bundle")
        else:
            identity = {"operation_id": "psroot_"+uuid.uuid4().hex, "bundle_digest": bundle.manifest["bundle_digest"]}
            atomic_write_json(binding, identity)
        operation_id = identity["operation_id"]
        begun = self._call("begin", {"operation_id": operation_id, "manifest": dict(bundle.manifest),
            "platform_path": platform_path, "environment": environment, "authoring": self.authoring,
            **({'purpose':'release'} if retain_only else {})})
        if begun["status"] == "uploading":
            for object_digest, content in bundle.payloads.items():
                for index in range(max(1, (len(content)+CHUNK_BYTES-1)//CHUNK_BYTES)):
                    raw = content[index*CHUNK_BYTES:(index+1)*CHUNK_BYTES]
                    self._call("chunk", {"operation_id": operation_id, "digest": object_digest,
                        "index": index, "content": base64.b64encode(raw).decode("ascii")})
        if retain_only:
            return self._call('release_seal', {'operation_id':operation_id}, timeout=550)
        prepared = self._call("prepare", {"operation_id": operation_id}, timeout=550)
        atomic_write_json(workspace / "publication-plan.json", prepared["plan"])
        identity["plan_digest"] = prepared["plan_digest"]
        atomic_write_json(binding, identity)
        return {"ok": True, "plan_sha256": prepared["plan_digest"],
                "deployment_digest": prepared["plan"]["pointer"]["deployment_digest"],
                "pointer_digest": prepared["plan"]["pointer"]["pointer_digest"]}

    def retain_release(self, *, site_dir: Path, workspace: Path, platform_path: str) -> dict[str, Any]:
        session = getattr(self.http, 'session', None)
        if callable(session):
            with session(timeout=550) as connection:
                transport = RootPublicationDelivery(connection)
                transport.authoring = dict(self.authoring)
                return transport._prepare(site_dir=site_dir, workspace=workspace,
                    platform_path=platform_path, environment='prod', retain_only=True)
        return self._prepare(site_dir=site_dir, workspace=workspace, platform_path=platform_path,
                             environment='prod', retain_only=True)

    def list_releases(self, site_id: str, *, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        return self._call('release_list', {'site_id':site_id,'offset':offset,'limit':limit},timeout=15)

    def supports_release_library(self) -> bool:
        return self._call('health',{},timeout=_STATUS_OBSERVATION_TIMEOUT).get('features',{}).get('domain_release_library') is True

    def prepare_domain_publication(self, **arguments) -> dict[str, Any]:
        return self._call('release_publish_prepare', arguments, timeout=550)

    def publish_domain_publication(self, **arguments) -> dict[str, Any]:
        return self._call('release_publish_commit', arguments, timeout=550)

    def domain_publication_status(self, operation_id: str) -> dict[str, Any]:
        return self._call('release_publish_status', {'operation_id':operation_id}, timeout=15)

    def publish(self, *, site_dir: Path, workspace: Path, platform_path: str, plan_digest: str, environment: str = "prod") -> dict[str, Any]:
        identity = json.loads((workspace/"root-operation.json").read_text("utf-8"))
        plan = json.loads((workspace/"publication-plan.json").read_text("utf-8"))
        if identity["plan_digest"] != plan_digest or plan["platform_path"] != platform_path or plan["environment"] != environment:
            raise ValueError("reviewed Root publication candidate changed")
        bundle = build_delivery_bundle(site_dir)
        if bundle.manifest["bundle_digest"] != identity["bundle_digest"]:
            raise ValueError("reviewed Root publication bytes changed")
        status = self._call("status", {"operation_id": identity["operation_id"]})
        if status["status"] == "published":
            return status["receipt"]
        if status["status"] == "reprepare_required":
            raise RootPublicationTransportError("publication_reprepare_required", "Publication tooling changed; prepare this revision again.")
        if status["status"] != "prepared":
            raise RootPublicationTransportError("publication_reconciliation_required", "Root publication is pending reconciliation; it will not be repeated.")
        result = self._call("publish", {"operation_id": identity["operation_id"], "plan_digest": plan_digest, "confirmed": True}, timeout=550)
        return result["receipt"]

    def _domain(self, command: str, hostname: str, *, confirmed: bool = False) -> dict[str, Any]:
        return self._call("domain", {"command": command, "hostname": hostname,
            "site_id": self.authoring.get("site_id"), "confirmed": confirmed},
            timeout=_STATUS_OBSERVATION_TIMEOUT if command == "status" else 45.0)

    def request_domain(self, hostname: str) -> dict[str, Any]:
        return self._domain("request", hostname)

    def status_domain(self, hostname: str) -> dict[str, Any]:
        return self._domain("status", hostname)

    def activate_domain(self, hostname: str, site_id: str) -> dict[str, Any]:
        if site_id != self.authoring.get("site_id"):
            raise ValueError("domain site identity changed")
        return self._domain("activate", hostname, confirmed=True)
