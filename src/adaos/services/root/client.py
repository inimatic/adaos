# src\adaos\services\root\client.py
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import httpx
import logging
import time
import json
import hashlib
import os
import ssl
import threading
import uuid
from typing import Any, Iterator, Mapping, MutableMapping, Optional, Tuple
from urllib.parse import quote

from adaos.services.zone_hosts import DEFAULT_PUBLIC_ROOT_BASE_URL


class RootHttpError(RuntimeError):
    """Raised when the Root API returns an error response."""

    def __init__(self, message: str, *, status_code: int, error_code: str | None = None, payload: Any | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload


_ROOT_HTTP_LOG = logging.getLogger("adaos.root-http")

# Loading the Windows certificate stores is CPU-heavy and holds the GIL for a
# noticeable amount of time. Root heartbeats and NATS credential refreshes
# construct short-lived clients, so rebuilding the same default context on
# every call can stall unrelated API work for seconds. HTTPX loads client
# certificates into SSLContext, so cached contexts must be partitioned by that
# credential, including a separate certificate-free context for scoped Bearers.
_SSL_CONTEXT_CACHE: dict[tuple[Any, ...], ssl.SSLContext] = {}
_SSL_CONTEXT_CACHE_LOCK = threading.Lock()


@dataclass(slots=True)
class _RoutineRootHttpLogWindow:
    started_at: float
    count: int = 0
    duration_total_s: float = 0.0
    duration_max_s: float = 0.0


_ROUTINE_ROOT_HTTP_LOG_WINDOWS: dict[tuple[str, str, str, int], _RoutineRootHttpLogWindow] = {}
_ROUTINE_ROOT_HTTP_LOG_LOCK = threading.Lock()


def _is_routine_control_report(method: str, path: str) -> bool:
    return method.upper() == "POST" and str(path or "").rstrip("/") in {
        "/v1/hub/control/report", "/v1/hub/communication/max/input/poll",
        "/v1/hub/communication/max/input/ack", "/v1/hub/communication/max/receipt/status",
    }


def _trace_root_http_request(path: str) -> bool:
    normalized = str(path or "").strip()
    if normalized.startswith("/v1/hub/control/"):
        return True
    raw = str(os.getenv("ADAOS_ROOT_HTTP_TRACE_PREFIXES") or "").strip()
    if not raw:
        return False
    prefixes = [item.strip() for item in raw.replace(";", ",").split(",") if item.strip()]
    return any(normalized.startswith(prefix) for prefix in prefixes)


def _log_root_http_success(
    method: str,
    path: str,
    duration_s: float,
    status_code: int,
    *,
    base_url: str | None = None,
) -> None:
    if not _is_routine_control_report(method, path):
        _ROOT_HTTP_LOG.info(
            "root http response method=%s base_url=%s path=%s duration_s=%.3f status=%s",
            method,
            str(base_url or ""),
            path,
            duration_s,
            status_code,
        )
        return

    slow_s = _env_timeout_s(
        "ADAOS_ROOT_HTTP_SLOW_RESPONSE_S",
        1.0,
        minimum=0.05,
        maximum=30.0,
    )
    if duration_s >= slow_s:
        _ROOT_HTTP_LOG.warning(
            "root http slow response method=%s base_url=%s path=%s duration_s=%.3f status=%s threshold_s=%.3f",
            method,
            str(base_url or ""),
            path,
            duration_s,
            status_code,
            slow_s,
        )
        return

    if str(os.getenv("ADAOS_ROOT_HTTP_ROUTINE_LOG_EACH") or "").strip().lower() in {"1", "true", "yes", "on"}:
        _ROOT_HTTP_LOG.debug(
            "root http response method=%s base_url=%s path=%s duration_s=%.3f status=%s",
            method,
            str(base_url or ""),
            path,
            duration_s,
            status_code,
        )
        return

    now = time.monotonic()
    interval_s = _env_timeout_s(
        "ADAOS_ROOT_HTTP_ROUTINE_SUMMARY_INTERVAL_S",
        300.0,
        minimum=1.0,
        maximum=3600.0,
    )
    key = (method.upper(), str(base_url or ""), str(path or ""), int(status_code))
    summary: tuple[int, float, float, float] | None = None
    with _ROUTINE_ROOT_HTTP_LOG_LOCK:
        window = _ROUTINE_ROOT_HTTP_LOG_WINDOWS.get(key)
        if window is None or now < window.started_at:
            window = _RoutineRootHttpLogWindow(started_at=now)
            _ROUTINE_ROOT_HTTP_LOG_WINDOWS[key] = window
        window.count += 1
        window.duration_total_s += max(0.0, float(duration_s))
        window.duration_max_s = max(window.duration_max_s, max(0.0, float(duration_s)))
        elapsed_s = max(0.0, now - window.started_at)
        if elapsed_s >= interval_s:
            summary = (
                window.count,
                elapsed_s,
                window.duration_total_s / max(1, window.count),
                window.duration_max_s,
            )
            _ROUTINE_ROOT_HTTP_LOG_WINDOWS[key] = _RoutineRootHttpLogWindow(started_at=now)
    if summary is not None:
        count, elapsed_s, average_s, maximum_s = summary
        _ROOT_HTTP_LOG.debug(
            "root http routine summary method=%s base_url=%s path=%s count=%s window_s=%.1f avg_duration_s=%.3f max_duration_s=%.3f status=%s",
            method,
            str(base_url or ""),
            path,
            count,
            elapsed_s,
            average_s,
            maximum_s,
            status_code,
        )


def _env_timeout_s(name: str, default: float, *, minimum: float = 0.25, maximum: float = 120.0) -> float:
    raw = str(os.getenv(name) or "").strip()
    if raw:
        try:
            value = float(raw)
        except Exception:
            value = default
    else:
        value = default
    return max(float(minimum), min(float(value), float(maximum)))


@dataclass(slots=True)
class _SessionRootHttpClient:
    owner: Any
    client: httpx.Client

    @property
    def base_url(self) -> str:
        return str(self.owner.base_url)

    @property
    def verify(self) -> str | bool | ssl.SSLContext:
        return self.owner.verify

    @property
    def cert(self) -> Optional[Tuple[str, str]]:
        return self.owner.cert

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        return self.owner._request(method, path, client=self.client, **kwargs)


@dataclass(slots=True)
class RootHttpClient:
    """HTTP client for the Inimatic Root API."""

    base_url: str = DEFAULT_PUBLIC_ROOT_BASE_URL
    timeout: float = 15.0
    verify: str | bool | ssl.SSLContext = True
    # mTLS client cert (cert_file, key_file)
    cert: Optional[Tuple[str, str]] = None
    # default headers applied to every request (can be overridden/extended)
    default_headers: dict[str, str] = field(default_factory=dict)

    # ---------- public helpers ------------------------------------------------
    @classmethod
    def from_hub_config(cls, config: Any, *, fallback_base_url: str | None = None) -> "RootHttpClient | None":
        """Use the existing Hub certificate, never a platform administration token."""
        if config is None:
            return None
        cert_path, key_path, ca_path = config.hub_cert_path(), config.hub_key_path(), config.ca_cert_path()
        if not cert_path.is_file() or not key_path.is_file():
            return None
        base_url = getattr(getattr(config, "root_settings", None), "base_url", None) or fallback_base_url
        if not base_url:
            return None
        return cls(base_url=base_url, verify=str(ca_path) if ca_path.is_file() else True,
                   cert=(str(cert_path), str(key_path)))

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        access_token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> "RootHttpClient":
        """
        Factory that extracts base_url, mTLS paths and composes default headers.

        Expected settings fields (optional):
          - settings.root_settings.base_url, settings.root.base_url, settings.root.api_base, or settings.api_base
          - settings.pki.ca, settings.pki.cert, settings.pki.key
        """
        # base_url resolution
        root_settings = getattr(settings, "root_settings", None)
        root = getattr(settings, "root", None)
        base_url = (
            getattr(root_settings, "base_url", None)
            or getattr(root, "base_url", None)
            or getattr(root, "api_base", None)
            or getattr(settings, "root_base_url", None)
            or getattr(settings, "api_base", None)
            or DEFAULT_PUBLIC_ROOT_BASE_URL
        )

        # TLS verification (CA) & client cert
        ca_path = getattr(getattr(settings, "pki", None), "ca", None)
        cert_path = getattr(getattr(settings, "pki", None), "cert", None)
        key_path = getattr(getattr(settings, "pki", None), "key", None)

        verify: str | bool | ssl.SSLContext = True
        cert_tuple: Optional[Tuple[str, str]] = None

        if ca_path and os.path.exists(ca_path):
            verify = ca_path
        if cert_path and key_path and os.path.exists(cert_path) and os.path.exists(key_path):
            cert_tuple = (cert_path, key_path)

        # default headers
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if extra_headers:
            headers.update({str(k): str(v) for k, v in extra_headers.items()})

        return cls(base_url=base_url, verify=verify, cert=cert_tuple, default_headers=headers)

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        data: Any | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        accept_204: bool = False,
        timeout: float | None = None,
        response_bytes: bool = False,
    ) -> Any:
        """
        Public wrapper that automatically applies mTLS and default headers.
        """
        merged_headers: MutableMapping[str, str] | None = None
        if self.default_headers or headers:
            merged_headers = dict(self.default_headers)
            if headers:
                merged_headers.update({str(k): str(v) for k, v in headers.items()})

        return self._request(
            method,
            path,
            json=json,
            data=data,
            params=params,
            headers=merged_headers,
            verify=self.verify,
            cert=self.cert,
            timeout=timeout or self.timeout,
            accept_204=accept_204,
            response_bytes=response_bytes,
        )

    @contextmanager
    def session(self, *, timeout: float | None = None) -> Iterator[Any]:
        """Reuse one HTTP connection pool for a bounded sequence of requests."""

        effective_verify = self._effective_verify(self.verify, cert=self.cert)
        with httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.timeout,
            verify=effective_verify,
            # Cached contexts already contain their client identity. HTTPX
            # would otherwise load_cert_chain into a context in active use.
            cert=None if self.cert and effective_verify is not self.verify and isinstance(effective_verify, ssl.SSLContext) else self.cert,
            headers=self.default_headers,
        ) as client:
            yield _SessionRootHttpClient(owner=self, client=client)

    @staticmethod
    def _effective_verify(
        verify: str | bool | ssl.SSLContext,
        *,
        cert: tuple[str, str] | None = None,
    ) -> str | bool | ssl.SSLContext:
        if isinstance(verify, ssl.SSLContext) or verify is False:
            return verify
        effective_verify = verify
        cache_key: tuple[Any, ...] | None = None
        ca_path: Path | None = None
        if effective_verify is True:
            cache_key = ("default",)
        elif isinstance(effective_verify, str):
            mode = (os.getenv("ADAOS_ROOT_CA_MODE") or "append").strip().lower()
            ca_path = Path(effective_verify)
            try:
                stat = ca_path.stat()
                cache_key = (
                    "append" if mode == "append" else "replace",
                    str(ca_path.resolve()),
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                )
            except OSError:
                cache_key = None
        if cache_key is None:
            return effective_verify
        if cert is not None:
            try:
                credential_key = []
                for filename in cert:
                    credential_path = Path(filename).resolve()
                    credential_stat = credential_path.stat()
                    credential_key.append((str(credential_path), credential_stat.st_mtime_ns, credential_stat.st_size))
                cache_key += ("client_certificate", tuple(credential_key))
            except OSError:
                # Leave invalid/missing credentials to HTTPX, using a fresh
                # context rather than contaminating the certificate-free cache.
                return effective_verify
        with _SSL_CONTEXT_CACHE_LOCK:
            cached = _SSL_CONTEXT_CACHE.get(cache_key)
            if cached is not None:
                return cached
            ca = {} if ca_path is None else {"capath" if ca_path.is_dir() else "cafile": str(ca_path)}
            ctx = ssl.create_default_context(**(ca if cache_key[0] == "replace" else {}))
            if ca and cache_key[0] == "append":
                ctx.load_verify_locations(**ca)
            if cert is not None:
                # Finish configuration under the cache lock, before publishing
                # the context to concurrent clients and TLS handshakes.
                ctx.load_cert_chain(*cert)
            _SSL_CONTEXT_CACHE[cache_key] = ctx
            return ctx

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        data: Any | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
        timeout: float | None = None,
        accept_204: bool = False,
        response_bytes: bool = False,
        client: httpx.Client | None = None,
    ) -> Any:
        trace_request = _trace_root_http_request(path)
        started = time.perf_counter()
        request_headers: MutableMapping[str, str] | None = None
        if headers:
            request_headers = {str(k): str(v) for k, v in headers.items()}
        original_verify = self.verify if verify is None else verify
        effective_verify = self._effective_verify(original_verify, cert=cert)
        transport_cert = None if cert and effective_verify is not original_verify and isinstance(effective_verify, ssl.SSLContext) else cert
        try:
            if client is not None:
                response = client.request(
                    method,
                    path,
                    params=params,
                    json=json,
                    data=data,
                    headers=request_headers,
                    timeout=timeout or self.timeout,
                )
            else:
                with httpx.Client(
                    base_url=self.base_url,
                    timeout=timeout or self.timeout,
                    verify=effective_verify,
                    cert=transport_cert,
                ) as transient_client:
                    response = transient_client.request(
                        method,
                        path,
                        params=params,
                        json=json,
                        data=data,
                        headers=request_headers,
                    )
        except httpx.RequestError as exc:  # pragma: no cover - network errors are environment specific
            if trace_request:
                _ROOT_HTTP_LOG.warning(
                    "root http failed method=%s base_url=%s path=%s duration_s=%.3f error_type=%s error=%s",
                    method,
                    self.base_url,
                    path,
                    time.perf_counter() - started,
                    type(exc).__name__,
                    str(exc),
                )
            raise RootHttpError(f"{method} {path} failed: {exc}", status_code=0) from exc

        content: Any | None = None
        if response.content:
            if response_bytes and response.status_code < 400:
                content = bytes(response.content)
            else:
                try:
                    content = response.json()
                except ValueError:
                    content = response.text

        if response.status_code == 204 and accept_204:
            if trace_request:
                _log_root_http_success(
                    method,
                    path,
                    time.perf_counter() - started,
                    response.status_code,
                    base_url=self.base_url,
                )
            return {}

        if response.status_code >= 400:
            error_code: str | None = None
            message = response.text or f"HTTP {response.status_code}"
            if isinstance(content, Mapping):
                detail = content.get("detail") or content.get("message") or content.get("error")
                if isinstance(detail, str):
                    message = detail
                code = content.get("code") or content.get("error")
                if isinstance(code, str):
                    error_code = code
            if trace_request:
                _ROOT_HTTP_LOG.warning(
                    "root http response method=%s base_url=%s path=%s duration_s=%.3f status=%s error_code=%s",
                    method,
                    self.base_url,
                    path,
                    time.perf_counter() - started,
                    response.status_code,
                    error_code,
                )
            raise RootHttpError(message, status_code=response.status_code, error_code=error_code, payload=content)

        if trace_request:
            _log_root_http_success(method, path, time.perf_counter() - started, response.status_code, base_url=self.base_url)
        return content if content is not None else {}

    # ------------------------------------------------------------------
    # Legacy owner authentication endpoints (used by internal services)
    # ------------------------------------------------------------------
    def owner_start(self, owner_id: str) -> dict:
        return dict(self._request("POST", "/v1/auth/owner/start", json={"owner_id": owner_id}))

    def owner_poll(self, device_code: str) -> dict:
        return dict(self._request("POST", "/v1/auth/owner/poll", json={"device_code": device_code}))

    def token_refresh(self, refresh_token: str) -> dict:
        return dict(self._request("POST", "/v1/auth/owner/refresh", json={"refresh_token": refresh_token}))

    def whoami(self, access_token: str) -> dict:
        headers = {"Authorization": f"Bearer {access_token}"}
        result = self._request("GET", "/v1/whoami", headers=headers)
        return dict(result) if isinstance(result, Mapping) else {}

    # Owner hubs --------------------------------------------------------
    def owner_hubs_list(self, access_token: str) -> list[dict]:
        headers = {"Authorization": f"Bearer {access_token}"}
        result = self._request("GET", "/v1/owner/hubs", headers=headers)
        if isinstance(result, list):
            return [dict(item) for item in result if isinstance(item, Mapping)]
        return []

    def owner_hubs_add(self, access_token: str, hub_id: str) -> dict:
        headers = {"Authorization": f"Bearer {access_token}"}
        payload = {"hub_id": hub_id}
        return dict(self._request("POST", "/v1/owner/hubs", headers=headers, json=payload))

    # PKI ---------------------------------------------------------------
    def pki_enroll(self, access_token: str, hub_id: str, csr_pem: str, ttl: str | None) -> dict:
        headers = {"Authorization": f"Bearer {access_token}"}
        payload: dict[str, Any] = {"hub_id": hub_id, "csr_pem": csr_pem}
        if ttl:
            payload["ttl"] = ttl
        return dict(self._request("POST", "/v1/pki/enroll", headers=headers, json=payload))

    # ------------------------------------------------------------------
    # Root bootstrap & developer endpoints
    # ------------------------------------------------------------------
    def request_bootstrap_token(
        self,
        root_token: str,
        *,
        meta: Mapping[str, Any] | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        payload = dict(meta or {})
        return dict(self._request("POST", "/v1/bootstrap_token", json=payload, headers=headers, verify=(verify if verify is not None else self.verify), timeout=30.0))

    def register_subnet(
        self,
        csr_pem: str,
        *,
        bootstrap_token: str,
        verify: str | bool | ssl.SSLContext | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        headers: dict[str, str] = {"X-Bootstrap-Token": bootstrap_token}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        payload = {"csr_pem": csr_pem}
        return dict(self._request("POST", "/v1/subnets/register", json=payload, headers=headers, verify=(verify if verify is not None else self.verify), timeout=120.0))

    def dev_logs(
        self,
        *,
        root_token: str,
        minutes: int = 30,
        limit: int = 2000,
        hub_id: str | None = None,
        contains: str | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {"minutes": int(minutes), "limit": int(limit)}
        if hub_id:
            params["hub_id"] = hub_id
        if contains:
            params["contains"] = contains
        return dict(
            self._request(
                "GET",
                "/v1/dev/logs",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def dev_log_files(
        self,
        *,
        root_token: str,
        contains: str | None = None,
        limit: int = 500,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {"limit": int(limit)}
        if contains:
            params["contains"] = contains
        return dict(
            self._request(
                "GET",
                "/v1/dev/log_files",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def dev_log_tail(
        self,
        *,
        root_token: str,
        file: str,
        lines: int = 200,
        max_bytes: int = 2_000_000,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {"file": str(file), "lines": int(lines), "max_bytes": int(max_bytes)}
        return dict(
            self._request(
                "GET",
                "/v1/dev/log_tail",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def device_authorize(
        self,
        *,
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> dict:
        body = dict(payload or {})
        return dict(
            self._request("POST", "/v1/auth/owner/start", json=body, verify=(verify if verify is not None else self.verify), cert=(cert if cert is not None else self.cert))
        )

    def device_poll(
        self,
        device_code: str,
        *,
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        body = {"device_code": device_code}
        return dict(self._request("POST", "/v1/auth/owner/poll", json=body, verify=(verify if verify is not None else self.verify), cert=(cert if cert is not None else self.cert)))

    def push_skill_draft(
        self,
        *,
        name: str,
        archive_b64: str,
        node_id: str | None,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        sha256: str | None = None,
    ) -> dict:
        payload: dict[str, Any] = {"name": name, "archive_b64": archive_b64}
        if node_id:
            payload["node_id"] = node_id
        if sha256:
            payload["sha256"] = sha256
        if message:
            payload["message"] = message
        if metadata:
            payload["metadata"] = dict(metadata)
        return dict(
            self._request("POST", "/v1/skills/draft", json=payload, verify=(self.verify if verify is None else verify), cert=(self.cert if cert is None else cert), timeout=120.0)
        )

    def delete_draft_artifact(
        self,
        *,
        kind: str,
        name: str,
        node_id: str | None,  # если хаб удаляет драфт «от имени ноды»
        all_nodes: bool,  # true — для хаба удалить у всех нод
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 30.0,
    ) -> dict:
        params: dict[str, Any] = {"name": name}
        if node_id:
            params["node_id"] = node_id
        if all_nodes:
            params["all_nodes"] = "true"
        return dict(
            self._request(
                "DELETE",
                f"/v1/{kind}/draft",
                params=params,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
                accept_204=True,
            )
        )

    def delete_skill_draft(self, **kw) -> dict:
        kw["kind"] = "skills"
        return self.delete_draft_artifact(**kw)

    def delete_scenario_draft(self, **kw) -> dict:
        kw["kind"] = "scenarios"
        return self.delete_draft_artifact(**kw)

    def delete_registry_artifact(
        self,
        *,
        kind: str,  # 'skills' | 'scenarios'
        name: str,
        version: str | None,
        all_versions: bool,
        force: bool,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 30.0,
    ) -> dict:
        params: dict[str, Any] = {"name": name}
        if version:
            params["version"] = version
        if all_versions:
            params["all_versions"] = "true"
        if force:
            params["force"] = "true"
        try:
            return dict(
                self._request(
                    "DELETE",
                    f"/v1/{kind}/registry",
                    params=params,
                    verify=(self.verify if verify is None else verify),
                    cert=(self.cert if cert is None else cert),
                    timeout=timeout,
                    accept_204=True,
                )
            )
        except RootHttpError as exc:
            # registry может отсутствовать — это НЕ ошибка удаления (идемпотентность)
            if getattr(exc, "status_code", None) == 404:
                return {}
            raise

    # шорткаты
    def delete_skill_registry(self, **kw) -> dict:
        kw["kind"] = "skills"
        return self.delete_registry_artifact(**kw)

    def delete_scenario_registry(self, **kw) -> dict:
        kw["kind"] = "scenarios"
        return self.delete_registry_artifact(**kw)

    def project_source_operation(self, action: str, payload: dict, *, verify=None, cert=None) -> dict:
        route = {'status': 'status', 'read': 'receipt', 'write': 'checkpoint', 'tree': 'tree'}[action]
        kwargs = {'json': payload} if action == 'write' else {'params': payload}
        return dict(self._request('POST' if action == 'write' else 'GET',
            f'/v1/projects/source/{route}', verify=self.verify if verify is None else verify,
            cert=self.cert if cert is None else cert, timeout=120.0, **kwargs))

    def get_draft_info(
        self,
        *,
        kind: str,  # 'skills' | 'scenarios'
        name: str,
        node_id: str | None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict:
        params: dict[str, Any] = {"name": name}
        if node_id:
            params["node_id"] = node_id
        # This is an idempotent read before a transactional Forge write. A
        # transient ingress failure must not discard an already validated
        # candidate. Writes retain their separate reconciliation protocol.
        deadline = time.monotonic() + max(0.1, float(timeout))
        last_error: RootHttpError | None = None
        for attempt in range(3):
            # Reserve time for the next connection attempt. Giving the first
            # read the whole deadline meant a real connection timeout never
            # exercised the retry policy at all.
            remaining = deadline - time.monotonic()
            if remaining <= 0 and last_error is not None:
                raise last_error
            attempt_timeout = remaining / (3 - attempt)
            try:
                return dict(
                    self._request(
                        "GET",
                        f"/v1/{kind}/draft",
                        params=params,
                        verify=(self.verify if verify is None else verify),
                        cert=(self.cert if cert is None else cert),
                        timeout=max(0.001, attempt_timeout),
                    )
                )
            except RootHttpError as exc:
                last_error = exc
                remaining = deadline - time.monotonic()
                if attempt == 2 or exc.status_code not in {0, 502, 503, 504} or remaining <= 0:
                    raise
                _ROOT_HTTP_LOG.warning("forge draft read retry kind=%s status=%s attempt=%s remaining_s=%.3f", kind, exc.status_code, attempt + 1, remaining)
                time.sleep(min(0.25 * 2 ** attempt, remaining / (3 - attempt)))

    def get_skill_draft_info(self, **kw) -> dict:
        kw["kind"] = "skills"
        return self.get_draft_info(**kw)

    def get_scenario_draft_info(self, **kw) -> dict:
        kw["kind"] = "scenarios"
        return self.get_draft_info(**kw)

    def get_draft_source_tree(
        self,
        *,
        kind: str,
        name: str,
        revision: str,
        node_id: str | None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict:
        params: dict[str, Any] = {"name": name, "revision": revision}
        if node_id:
            params["node_id"] = node_id
        return dict(
            self._request(
                "GET",
                f"/v1/{kind}/draft/tree",
                params=params,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
            )
        )

    def get_draft_archive(
        self,
        *,
        kind: str,  # 'skills' | 'scenarios'
        name: str,
        node_id: str | None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 60.0,
    ) -> dict:
        params: dict[str, Any] = {"name": name}
        if node_id:
            params["node_id"] = node_id
        return dict(
            self._request(
                "GET",
                f"/v1/{kind}/draft/archive",
                params=params,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
            )
        )

    def get_skill_draft_archive(self, **kw) -> dict:
        kw["kind"] = "skills"
        return self.get_draft_archive(**kw)

    def get_scenario_draft_archive(self, **kw) -> dict:
        kw["kind"] = "scenarios"
        return self.get_draft_archive(**kw)

    def get_skill_model_manifest(
        self,
        *,
        name: str,
        label: str = "current",
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict:
        return dict(
            self._request(
                "GET",
                f"/v1/skills/{name}/models/{label}/manifest",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
            )
        )

    def upload_skill_model_artifact(
        self,
        *,
        name: str,
        artifact: str,
        file_path: Path,
        sha256: str,
        size_bytes: int,
        label: str = "current",
        metadata: Mapping[str, Any] | None = None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 900.0,
    ) -> dict:
        if size_bytes > 16 * 1024 * 1024:
            return self.upload_skill_model_artifact_chunked(
                name=name,
                artifact=artifact,
                file_path=file_path,
                sha256=sha256,
                size_bytes=size_bytes,
                label=label,
                metadata=metadata,
                verify=verify,
                cert=cert,
                timeout=timeout,
            )
        params: dict[str, Any] = {"sha256": sha256, "size_bytes": str(size_bytes)}
        if metadata:
            params["metadata"] = json.dumps(dict(metadata), ensure_ascii=False, separators=(",", ":"))
        with Path(file_path).open("rb") as fh:
            return dict(
                self._request(
                    "POST",
                    f"/v1/skills/{name}/models/{label}/{artifact}",
                    data=fh,
                    params=params,
                    headers={"Content-Type": "application/octet-stream"},
                    verify=(self.verify if verify is None else verify),
                    cert=(self.cert if cert is None else cert),
                    timeout=timeout,
                )
            )

    def upload_skill_model_artifact_chunked(
        self,
        *,
        name: str,
        artifact: str,
        file_path: Path,
        sha256: str,
        size_bytes: int,
        label: str = "current",
        metadata: Mapping[str, Any] | None = None,
        chunk_size: int = 512 * 1024,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 900.0,
    ) -> dict:
        upload_id = uuid.uuid4().hex
        total_chunks = 0
        with Path(file_path).open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                chunk_sha = hashlib.sha256(chunk).hexdigest()
                for attempt in range(5):
                    try:
                        self._request(
                            "POST",
                            f"/v1/skills/{name}/models/{label}/{artifact}/chunks/{upload_id}/{total_chunks}",
                            data=chunk,
                            params={"chunk_sha256": chunk_sha},
                            headers={"Content-Type": "application/octet-stream"},
                            verify=(self.verify if verify is None else verify),
                            cert=(self.cert if cert is None else cert),
                            timeout=timeout,
                        )
                        break
                    except RootHttpError as exc:
                        if attempt >= 4 or exc.status_code not in {0, 502, 503, 504}:
                            raise
                        time.sleep(min(8.0, 0.5 * (2 ** attempt)))
                total_chunks += 1
        payload: dict[str, Any] = {
            "sha256": sha256,
            "size_bytes": size_bytes,
            "total_chunks": total_chunks,
        }
        if metadata:
            payload["metadata"] = dict(metadata)
        return dict(
            self._request(
                "POST",
                f"/v1/skills/{name}/models/{label}/{artifact}/chunks/{upload_id}/complete",
                json=payload,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
            )
        )

    def download_skill_model_artifact(
        self,
        *,
        name: str,
        artifact: str,
        dest_path: Path,
        label: str = "current",
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        timeout: float = 900.0,
    ) -> dict:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        effective_verify = self.verify if verify is None else verify
        if isinstance(effective_verify, str):
            mode = (os.getenv("ADAOS_ROOT_CA_MODE") or "append").strip().lower()
            if mode == "append":
                ca_path = Path(effective_verify)
                if ca_path.exists():
                    ctx = ssl.create_default_context()
                    ctx.load_verify_locations(cafile=str(ca_path))
                    effective_verify = ctx
        started = time.perf_counter()
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=timeout,
                verify=effective_verify,
                cert=(self.cert if cert is None else cert),
            ) as client:
                with client.stream(
                    "GET",
                    f"/v1/skills/{name}/models/{label}/{artifact}",
                    headers=dict(self.default_headers) or None,
                ) as response:
                    if response.status_code >= 400:
                        content: Any | None = None
                        try:
                            content = response.json()
                        except Exception:
                            content = response.text
                        message = response.text or f"HTTP {response.status_code}"
                        error_code = None
                        if isinstance(content, Mapping):
                            detail = content.get("detail") or content.get("message") or content.get("error")
                            if isinstance(detail, str):
                                message = detail
                            code = content.get("code") or content.get("error")
                            if isinstance(code, str):
                                error_code = code
                        raise RootHttpError(message, status_code=response.status_code, error_code=error_code, payload=content)
                    with tmp.open("wb") as fh:
                        for chunk in response.iter_bytes():
                            if chunk:
                                fh.write(chunk)
                    meta = {
                        "sha256": response.headers.get("x-adaos-model-sha256"),
                        "size_bytes": response.headers.get("x-adaos-model-size"),
                        "version_id": response.headers.get("x-adaos-model-version"),
                    }
            os.replace(tmp, dest)
            _log_root_http_success("GET", f"/v1/skills/{name}/models/{label}/{artifact}", time.perf_counter() - started, 200)
            return {key: value for key, value in meta.items() if value}
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def push_scenario_draft(
        self,
        *,
        name: str,
        archive_b64: str,
        node_id: str | None,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
        sha256: str | None = None,
    ) -> dict:
        payload: dict[str, Any] = {"name": name, "archive_b64": archive_b64}
        if node_id:
            payload["node_id"] = node_id
        if sha256:
            payload["sha256"] = sha256
        if message:
            payload["message"] = message
        if metadata:
            payload["metadata"] = dict(metadata)
        return dict(
            self._request(
                "POST", "/v1/scenarios/draft", json=payload, verify=(self.verify if verify is None else verify), cert=(self.cert if cert is None else cert), timeout=120.0
            )
        )

    def put_artifact_package(
        self,
        *,
        digest: str,
        archive_b64: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/artifacts/packages",
                json={"digest": digest, "archive_b64": archive_b64},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_artifact_storage_diagnostics(
        self,
        *,
        verify_content: bool = False,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "GET",
                "/v1/artifacts/storage/diagnostics",
                params={"verify_content": "true" if verify_content else "false"},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0 if verify_content else 30.0,
            )
        )

    def resolve_mcp_registry_read(self, ticket: str) -> Any:
        return self._request("POST", "/v1/hub/mcp/registry-read/resolve", json={"ticket": ticket},
                             verify=self.verify, cert=self.cert, timeout=2.0)

    def get_development_report_relay_identity(self, *, relay_token: str) -> dict:
        return dict(
            self.request(
                "GET",
                "/v1/root/applications/development-reports/relay/identity",
                headers={"X-AdaOS-Relay-Token": relay_token},
                timeout=30.0,
            )
        )

    def get_development_report_directory(self, *, relay_token: str) -> dict:
        return dict(
            self.request(
                "GET",
                "/v1/root/applications/development-reports/relay/directory",
                headers={"X-AdaOS-Relay-Token": relay_token},
                timeout=30.0,
            )
        )

    def accept_development_report_forward(
        self,
        *,
        envelope: Mapping[str, Any],
        offer: Mapping[str, Any],
        source_identity: Mapping[str, Any],
        relay_token: str,
    ) -> dict:
        return dict(
            self.request(
                "POST",
                "/v1/root/applications/development-reports/relay/forward",
                json={
                    "envelope": dict(envelope),
                    "offer": dict(offer),
                    "source_identity": dict(source_identity),
                },
                headers={"X-AdaOS-Relay-Token": relay_token},
                timeout=120.0,
            )
        )

    def flush_development_report_relay(self, *, relay_token: str) -> dict:
        return dict(
            self.request(
                "POST",
                "/v1/root/applications/development-reports/relay/flush",
                headers={"X-AdaOS-Relay-Token": relay_token},
                timeout=120.0,
            )
        )

    def publish_development_report_directory_entry(
        self,
        *,
        subnet_ref: str,
        home_zone: str,
        keys: list[Mapping[str, Any]],
        display_name: str | None = None,
    ) -> dict:
        return dict(
            self.request(
                "PUT",
                "/v1/hub/development-reports/directory",
                json={
                    "subnet_ref": subnet_ref,
                    "home_zone": home_zone,
                    "display_name": display_name,
                    "keys": [dict(item) for item in keys],
                },
                timeout=30.0,
            )
        )

    def get_shared_development_report_directory(self) -> dict:
        return dict(
            self.request(
                "GET",
                "/v1/hub/development-reports/directory",
                timeout=30.0,
            )
        )

    def enqueue_development_report_message(
        self,
        *,
        envelope: Mapping[str, Any],
    ) -> dict:
        return dict(
            self.request(
                "POST",
                "/v1/hub/development-reports/messages",
                json={"envelope": dict(envelope)},
                timeout=30.0,
            )
        )

    def poll_development_report_messages(self, *, limit: int = 20) -> dict:
        return dict(
            self.request(
                "GET",
                "/v1/hub/development-reports/messages",
                params={"limit": max(1, min(int(limit), 100))},
                timeout=30.0,
            )
        )

    def acknowledge_development_report_message(
        self,
        *,
        message_id: str,
        delivery_id: str,
        disposition: str,
    ) -> dict:
        return dict(
            self.request(
                "POST",
                f"/v1/hub/development-reports/messages/{quote(message_id, safe='')}/ack",
                json={
                    "delivery_id": delivery_id,
                    "disposition": disposition,
                },
                timeout=30.0,
            )
        )

    def put_artifact_package_bytes(
        self,
        *,
        digest: str,
        archive: bytes,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "PUT",
                f"/v1/artifacts/packages/{quote(digest, safe='')}/content",
                data=archive,
                headers={"Content-Type": "application/vnd.adaos.artifact-package+zip"},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_artifact_package(
        self,
        *,
        digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/packages/{quote(digest, safe='')}",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_artifact_package_bytes(
        self,
        *,
        digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> bytes:
        response = self._request(
            "GET",
            f"/v1/artifacts/packages/{quote(digest, safe='')}/content",
            headers={"Accept": "application/vnd.adaos.artifact-package+zip"},
            verify=(self.verify if verify is None else verify),
            cert=(self.cert if cert is None else cert),
            timeout=120.0,
            response_bytes=True,
        )
        if not isinstance(response, bytes):
            raise RootHttpError(
                "artifact package endpoint returned a non-binary response",
                status_code=502,
                error_code="invalid_artifact_package_response",
                payload=response,
            )
        return response

    def put_resolved_distribution_bytes(
        self,
        *,
        digest: str,
        archive: bytes,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "PUT",
                f"/v1/artifacts/distributions/{quote(digest, safe='')}/content",
                data=archive,
                headers={"Content-Type": "application/vnd.adaos.resolved-distribution+zip"},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_resolved_distribution_bytes(
        self,
        *,
        digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> bytes:
        response = self._request(
            "GET",
            f"/v1/artifacts/distributions/{quote(digest, safe='')}/content",
            headers={"Accept": "application/vnd.adaos.resolved-distribution+zip"},
            verify=(self.verify if verify is None else verify),
            cert=(self.cert if cert is None else cert),
            timeout=120.0,
            response_bytes=True,
        )
        if not isinstance(response, bytes):
            raise RootHttpError(
                "resolved distribution endpoint returned a non-binary response",
                status_code=502,
                error_code="invalid_resolved_distribution_response",
                payload=response,
            )
        return response

    def issue_application_release_link(
        self, link_id: str, *, recipient_ref: str, expires_at: str,
        archive: bytes, archive_digest: str, token_hash: str, verify=None, cert=None,
    ) -> dict[str, Any]:
        return dict(self._request(
            "PUT", f"/v1/artifacts/private-release-links/{quote(link_id, safe='')}",
            data=archive, headers={
                "Content-Type": "application/zip",
                "X-AdaOS-Release-Link-Recipient": recipient_ref,
                "X-AdaOS-Release-Link-Expires": expires_at,
                "X-AdaOS-Release-Link-Archive": archive_digest,
                "X-AdaOS-Release-Link-Token-Hash": token_hash,
            }, verify=verify, cert=self.cert if cert is None else cert, timeout=120.0,
        ))

    def redeem_application_release_link(
        self, link_id: str, *, publisher_ref: str, token: str, redemption_id: str, verify=None, cert=None,
    ) -> bytes:
        result = self._request(
            "POST", f"/v1/artifacts/private-release-links/{quote(link_id, safe='')}/redeem",
            json={"publisher_ref": publisher_ref, "token": token, "redemption_id": redemption_id},
            verify=verify, cert=self.cert if cert is None else cert, timeout=120.0, response_bytes=True,
        )
        if not isinstance(result, bytes):
            raise RootHttpError("private release link returned no archive", status_code=502)
        return result

    def revoke_application_release_link(self, link_id: str, *, verify=None, cert=None) -> dict[str, Any]:
        return dict(self._request(
            "POST", f"/v1/artifacts/private-release-links/{quote(link_id, safe='')}/revoke",
            json={}, verify=verify, cert=self.cert if cert is None else cert,
        ))

    def put_artifact_attestation(
        self,
        *,
        attestation: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/artifacts/attestations",
                json={"attestation": dict(attestation)},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def list_artifact_attestations(
        self,
        *,
        subject_kind: str,
        subject_digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        kind = quote(subject_kind, safe="")
        digest = quote(subject_digest, safe="")
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/attestations/{kind}/{digest}",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def put_application_catalog_bundle(self, bundle: bytes) -> dict[str, Any]:
        """Publish the current subnet's public signed catalog through its Hub certificate."""
        return dict(self.request(
            "PUT", "/v1/artifacts/application-catalog", data=bundle,
            headers={"Content-Type": "application/vnd.adaos.application-catalog+json"},
        ))

    def get_application_catalog_bundle(
        self, publisher_subnet: str, *, accepted_digest: str | None = None, allow_delta: bool = False,
    ) -> bytes | None:
        """Read a bounded transport envelope. Only the pinned receiver may admit it."""
        path = "/v1/artifacts/application-catalog/" + quote(publisher_subnet, safe="")
        media = "application/vnd.adaos.application-catalog+json"
        media_types = [media]
        if allow_delta and accepted_digest is not None:
            media_types.append("application/vnd.adaos.application-catalog-delta+json")
        headers = {"Accept": ", ".join(media_types)}
        if accepted_digest is not None:
            headers["If-None-Match"] = f'"{accepted_digest}"'
        try:
            with self.session() as session, session.client.stream("GET", path, headers=headers) as response:
                if response.status_code == 304 and accepted_digest is not None:
                    return None
                if response.status_code != 200:
                    raise RootHttpError("Root Application catalog request failed", status_code=response.status_code)
                if response.headers.get("content-type", "").split(";", 1)[0].strip() not in media_types:
                    raise RootHttpError("Root returned an unexpected Application catalog type", status_code=502)
                bundle = bytearray()
                for chunk in response.iter_bytes():
                    if len(bundle) + len(chunk) > 16 * 1024 * 1024:
                        raise RootHttpError("Root Application catalog exceeds the transport limit", status_code=502)
                    bundle.extend(chunk)
                return bytes(bundle)
        except httpx.RequestError as exc:
            raise RootHttpError("Root Application catalog transport unavailable", status_code=0) from exc

    def put_project_release(
        self,
        *,
        project_id: str,
        release_digest: str,
        release_plan: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        return dict(
            self._request(
                "POST",
                f"/v1/artifacts/projects/{project}/releases",
                json={
                    "release_digest": release_digest,
                    "release_plan": dict(release_plan),
                },
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_project_release(
        self,
        *,
        project_id: str,
        release_digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        digest = quote(release_digest, safe="")
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/projects/{project}/releases/{digest}",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def put_default_distribution(
        self,
        *,
        project_id: str,
        release_digest: str,
        descriptor: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        digest = quote(release_digest, safe="")
        return dict(
            self._request(
                "PUT",
                f"/v1/artifacts/projects/{project}/releases/{digest}/default-distribution",
                json={"descriptor": dict(descriptor)},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_default_distribution(
        self,
        *,
        project_id: str,
        release_digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        digest = quote(release_digest, safe="")
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/projects/{project}/releases/{digest}/default-distribution",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def put_release_attestation_set(
        self,
        *,
        project_id: str,
        release_digest: str,
        attestation_set: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        digest = quote(release_digest, safe="")
        return dict(
            self._request(
                "PUT",
                f"/v1/artifacts/projects/{project}/releases/{digest}/attestations",
                json={"attestation_set": dict(attestation_set)},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def get_release_attestation_set(
        self,
        *,
        project_id: str,
        release_digest: str,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        digest = quote(release_digest, safe="")
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/projects/{project}/releases/{digest}/attestations",
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def set_artifact_channel(
        self,
        *,
        project_id: str,
        channel: str,
        release_digest: str,
        expected_release_digest: str | None,
        source_branch: str = "main",
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        channel_id = quote(channel, safe="")
        return dict(
            self._request(
                "PUT",
                f"/v1/artifacts/projects/{project}/channels/{channel_id}",
                json={
                    "release_digest": release_digest,
                    "expected_release_digest": expected_release_digest,
                    **({"source_branch": source_branch} if source_branch != "main" else {}),
                },
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def get_artifact_channel(
        self,
        *,
        project_id: str,
        channel: str = "stable",
        source_branch: str = "main",
        timeout: float = 120.0,
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        project = quote(project_id, safe="")
        channel_id = quote(channel, safe="")
        return dict(
            self._request(
                "GET",
                f"/v1/artifacts/projects/{project}/channels/{channel_id}",
                **({"params": {"source_branch": source_branch}} if source_branch != "main" else {}),
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=timeout,
            )
        )

    def clear_artifact_channel(
        self,
        *,
        project_id: str,
        channel: str,
        expected_release_digest: str,
        source_branch: str = "main",
        verify: str | bool | ssl.SSLContext = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "DELETE",
                f"/v1/artifacts/projects/{quote(project_id, safe='')}/channels/{quote(channel, safe='')}",
                json={"expected_release_digest": expected_release_digest,
                      **({"source_branch": source_branch} if source_branch != "main" else {})},
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=120.0,
            )
        )

    def hub_core_update_report(
        self,
        *,
        payload: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/hub/core_update/report",
                json=dict(payload),
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def node_departure(self, *, payload: Mapping[str, Any]) -> dict:
        return dict(self._request(
            "POST", "/v1/hub/node-departure", json=dict(payload),
            verify=self.verify, cert=self.cert, timeout=20.0,
        ))

    def hub_control_report(
        self,
        *,
        payload: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/hub/control/report",
                json=dict(payload),
                headers=headers,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=_env_timeout_s("ADAOS_HUB_CONTROL_REPORT_TIMEOUT_S", 5.0, minimum=0.25, maximum=30.0),
            )
        )

    def hub_lifecycle_report(
        self,
        *,
        payload: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/hub/lifecycle/report",
                json=dict(payload),
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=_env_timeout_s(
                    "ADAOS_HUB_LIFECYCLE_REPORT_TIMEOUT_S",
                    5.0,
                    minimum=0.25,
                    maximum=30.0,
                ),
            )
        )

    def hub_memory_profile_report(
        self,
        *,
        payload: Mapping[str, Any],
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        return dict(
            self._request(
                "POST",
                "/v1/hub/memory_profile/report",
                json=dict(payload),
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )

    def root_dispatch_core_update(
        self,
        *,
        root_token: str,
        payload: Mapping[str, Any],
        rollback: bool = False,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        path = "/v1/hubs/core_update/rollback" if rollback else "/v1/hubs/core_update/start"
        return dict(
            self._request(
                "POST",
                path,
                json=dict(payload),
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_core_update_reports(
        self,
        *,
        root_token: str,
        hub_id: str | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {}
        if hub_id:
            params["hub_id"] = hub_id
        return dict(
            self._request(
                "GET",
                "/v1/hubs/core_update/reports",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_control_reports(
        self,
        *,
        root_token: str,
        hub_id: str | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {}
        if hub_id:
            params["hub_id"] = hub_id
        return dict(
            self._request(
                "GET",
                "/v1/hubs/control/reports",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_memory_profile_reports(
        self,
        *,
        root_token: str,
        hub_id: str | None = None,
        session_id: str | None = None,
        session_state: str | None = None,
        suspected_only: bool | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        params: dict[str, Any] = {}
        if hub_id:
            params["hub_id"] = hub_id
        if session_id:
            params["session_id"] = session_id
        if session_state:
            params["state"] = session_state
        if suspected_only is not None:
            params["suspected_only"] = "true" if suspected_only else "false"
        return dict(
            self._request(
                "GET",
                "/v1/hubs/memory_profile/reports",
                params=params,
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_memory_profile_report(
        self,
        *,
        root_token: str,
        session_id: str,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        return dict(
            self._request(
                "GET",
                f"/v1/hubs/memory_profile/reports/{session_id}",
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_memory_profile_artifact(
        self,
        *,
        root_token: str,
        session_id: str,
        artifact_id: str,
        offset: int = 0,
        max_bytes: int = 256 * 1024,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        return dict(
            self._request(
                "GET",
                f"/v1/hubs/memory_profile/reports/{session_id}/artifacts/{artifact_id}",
                params={
                    "offset": int(offset or 0),
                    "max_bytes": int(max_bytes or 256 * 1024),
                },
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_memory_profile_artifacts(
        self,
        *,
        root_token: str,
        session_id: str,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        return dict(
            self._request(
                "GET",
                f"/v1/hubs/memory_profile/reports/{session_id}/artifacts",
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def root_core_update_subnets(
        self,
        *,
        root_token: str,
        verify: str | bool | ssl.SSLContext | None = None,
    ) -> dict:
        headers = {"X-Root-Token": root_token}
        return dict(
            self._request(
                "GET",
                "/v1/hubs/core_update/subnets",
                headers=headers,
                verify=(verify if verify is not None else self.verify),
                timeout=30.0,
            )
        )

    def hub_core_update_release(
        self,
        *,
        branch: str | None = None,
        current_commit: str | None = None,
        verify: str | bool | ssl.SSLContext | None = None,
        cert: tuple[str, str] | None = None,
    ) -> dict:
        params: dict[str, Any] = {}
        if branch:
            params["branch"] = branch
        if current_commit:
            params["current_commit"] = current_commit
        return dict(
            self._request(
                "GET",
                "/v1/hub/core_update/release",
                params=params,
                verify=(self.verify if verify is None else verify),
                cert=(self.cert if cert is None else cert),
                timeout=30.0,
            )
        )


__all__ = ["RootHttpClient", "RootHttpError"]
