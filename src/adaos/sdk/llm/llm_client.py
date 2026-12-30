from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Mapping, Optional
import json
import base64
import io
from ipaddress import ip_address
import logging
import os
import re
import threading
import time
from urllib.parse import urlsplit

import requests
from adaos.services.agent_context import get_ctx
from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.services.zone_hosts import DEFAULT_PUBLIC_ROOT_BASE_URL


_LOG = logging.getLogger("adaos.sdk.llm")
_ROOT_LLM_HEALTH_CACHE: dict[str, tuple[float, bool, str]] = {}


class LlmJobWaitTimeout(TimeoutError):
    """The observer stopped waiting; the durable Root job was not cancelled."""

    def __init__(self, observation: Mapping[str, Any]):
        self.observation = dict(observation)
        provider = 'Core AI' if observation.get('funding_source') == 'personal_subscription' else 'Root LLM'
        super().__init__(
            f"{provider} job wait budget exhausted: {observation['job_id']} "
            f"status={observation['root_status']} reason={observation['reason']} "
            f"elapsed_ms={observation['elapsed_ms']} "
            f"last_poll_error={observation['last_poll_error'] or 'none'}"
        )


def _env_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    items: list[str] = []
    for raw in str(value).replace(";", ",").split(","):
        item = raw.strip()
        if item:
            items.append(item)
    return tuple(dict.fromkeys(items))


def _normalize_root_base_url(value: str | None) -> str:
    return str(value or "").strip().rstrip("/")


def _json_size_bytes(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
    except Exception:
        return len(str(value).encode("utf-8", errors="replace"))


def estimate_token_count_from_text(*parts: Any) -> int:
    payload = "\n".join(str(part or "").strip() for part in parts if str(part or "").strip())
    if not payload:
        return 0
    return max(1, (len(payload.encode("utf-8", errors="replace")) + 3) // 4)


def _env_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = str(os.getenv(name) or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except (TypeError, ValueError):
        value = float(default)
    return max(float(minimum), min(float(value), float(maximum)))


def _env_enabled(name: str, default: bool) -> bool:
    raw = str(os.getenv(name) or "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _current_ctx() -> Any | None:
    try:
        return get_ctx()
    except Exception:
        return None


def _current_node_config(ctx: Any | None) -> Any | None:
    if ctx is None:
        return None
    cfg = getattr(ctx, "config", None)
    if cfg is not None:
        return cfg
    try:
        from adaos.services.node_config import load_config

        return load_config(ctx=ctx)
    except Exception:
        return None


def _private_legacy_origin() -> str | None:
    endpoint = os.getenv("ADAOS_LLM_ENDPOINT")
    if not endpoint:
        return None
    from adaos.services.policy.caller import current_caller

    viewer = current_caller()
    if viewer is None or viewer.kind != "user":
        return None
    def origin(value: str, operation: str) -> str:
        parts = urlsplit(value)
        hostname = parts.hostname or ""
        try:
            loopback = ip_address(hostname).is_loopback
        except ValueError:
            loopback = hostname == "localhost"
        if (
            hostname and (parts.scheme == "https" or (parts.scheme == "http" and loopback))
            and parts.username is None and parts.password is None
            and not parts.query and not parts.fragment
            and parts.path.rstrip("/") in {f"/v1/llm/{operation}", f"/v1/hub/llm/{operation}"}
        ):
            host = f"[{hostname}]" if ":" in hostname else hostname
            port = parts.port
            authority = f"{host}:{port}" if port is not None and port != (443 if parts.scheme == "https" else 80) else host
            return f"{parts.scheme}://{authority}"
        raise ValueError("invalid private Root endpoint")

    try:
        base = origin(endpoint, "response")
        jobs = os.getenv("ADAOS_LLM_JOBS_ENDPOINT")
        if jobs and origin(jobs, "jobs") != base:
            raise ValueError("private Root endpoints have different origins")
        return base
    except ValueError as exc:
        raise RootHttpError(
            "Private inference requires one configured Root origin",
            status_code=421, error_code="llm_viewer_executing_root_required",
        ) from exc


def _root_base_url_for_ctx(ctx: Any | None, cfg: Any | None = None) -> str:
    root_settings = getattr(cfg, "root_settings", None) if cfg is not None else None
    settings = getattr(ctx, "settings", None) if ctx is not None else None
    base = str(
        _private_legacy_origin()
        or os.getenv("ADAOS_ROOT_LLM_BASE_URL")
        or os.getenv("ADAOS_LLM_ROOT_BASE_URL")
        or getattr(root_settings, "base_url", None)
        or getattr(settings, "api_base", None)
        or ""
    ).strip()
    return base.rstrip("/") or DEFAULT_PUBLIC_ROOT_BASE_URL


def _root_llm_base_urls(primary: RootHttpClient, *, prefer_global: bool = False) -> list[str]:
    private_origin = _private_legacy_origin()
    if private_origin:
        return [private_origin]
    urls: list[str] = []

    def add(value: str | None) -> None:
        url = _normalize_root_base_url(value)
        if url and url not in urls:
            urls.append(url)

    explicit_primary = os.getenv("ADAOS_ROOT_LLM_BASE_URL") or os.getenv("ADAOS_LLM_ROOT_BASE_URL")
    primary_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    global_url = DEFAULT_PUBLIC_ROOT_BASE_URL
    if explicit_primary:
        add(explicit_primary)
        add(primary_url)
    elif (
        prefer_global
        and primary_url
        and primary_url != global_url
        and primary_url.endswith(".api.inimatic.com")
    ):
        add(global_url)
        add(primary_url)
    else:
        add(primary_url)
    for item in _env_csv(os.getenv("ADAOS_ROOT_LLM_FALLBACK_BASE_URLS")):
        add(item)

    if (
        primary_url
        and primary_url != global_url
        and primary_url.endswith(".api.inimatic.com")
    ):
        add(global_url)
    return urls or [global_url]


def _root_llm_health_probe(
    http: RootHttpClient,
    base_url: str,
    *,
    timeout: float | None = None,
) -> tuple[bool, str]:
    """
    Probe a root endpoint before a job submit when another root is available.

    A dead regional root can otherwise hold the Builder chat for the full
    /v1/llm/jobs submit timeout while the TLS handshake stalls. The cache keeps
    repeated Builder turns from paying even the short probe timeout.
    """
    if not _env_enabled("ADAOS_ROOT_LLM_HEALTHCHECK", True):
        return True, "disabled"
    now = time.monotonic()
    cached = _ROOT_LLM_HEALTH_CACHE.get(base_url)
    if cached is not None:
        expires_at, ok, detail = cached
        if expires_at > now:
            return ok, detail
    probe_timeout = timeout if timeout is not None else _env_float(
        "ADAOS_ROOT_LLM_HEALTHCHECK_TIMEOUT_S",
        1.0,
        minimum=0.25,
        maximum=10.0,
    )
    try:
        raw = http.request("GET", "/v1/health", timeout=probe_timeout)
        ok = not (isinstance(raw, Mapping) and raw.get("ok") is False)
        detail = "ok" if ok else "health_not_ok"
    except Exception as exc:
        ok = False
        detail = f"{type(exc).__name__}: {exc}"
    ttl = _env_float(
        "ADAOS_ROOT_LLM_HEALTHCHECK_TTL_S" if ok else "ADAOS_ROOT_LLM_UNHEALTHY_TTL_S",
        30.0 if ok else 60.0,
        minimum=1.0,
        maximum=3600.0,
    )
    _ROOT_LLM_HEALTH_CACHE[base_url] = (now + ttl, ok, detail)
    return ok, detail


def _mark_root_llm_submit_unhealthy(base_url: str, detail: str) -> None:
    ttl = _env_float(
        "ADAOS_ROOT_LLM_UNHEALTHY_TTL_S",
        60.0,
        minimum=1.0,
        maximum=3600.0,
    )
    _ROOT_LLM_HEALTH_CACHE[_normalize_root_base_url(base_url)] = (
        time.monotonic() + ttl,
        False,
        str(detail or "submit_failed"),
    )


def _root_llm_poll_error_label(exc: Exception) -> str:
    if isinstance(exc, RootHttpError):
        status_code = int(getattr(exc, "status_code", 0) or 0)
        return _root_http_error_code(exc) or (f"http_{status_code}" if status_code else type(exc).__name__)
    return type(exc).__name__


def _retryable_llm_job_poll_error(exc: Exception) -> bool:
    if not isinstance(exc, RootHttpError):
        return False
    status_code = int(getattr(exc, "status_code", 0) or 0)
    if status_code in {0, 408, 429, 502, 503, 504}:
        return True
    code = _root_http_error_code(exc)
    if code in {"llm_proxy_upstream_failed"}:
        return True
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text or "bad gateway" in text or "temporarily unavailable" in text


def _root_http_client(ctx: Any | None = None) -> tuple[RootHttpClient, Any | None]:
    ctx = ctx if ctx is not None else _current_ctx()
    cfg = _current_node_config(ctx)
    base_url = _root_base_url_for_ctx(ctx, cfg)
    verify: str | bool = True
    cert_tuple: tuple[str, str] | None = None
    try:
        ca_path = cfg.ca_cert_path() if cfg is not None and hasattr(cfg, "ca_cert_path") else None
        verify_ca = str(os.getenv("ADAOS_ROOT_VERIFY_CA") or os.getenv("ADAOS_LLM_ROOT_VERIFY_CA") or "0").lower()
        if verify_ca in {"1", "true", "yes", "on"} and ca_path is not None and Path(ca_path).exists():
            verify = str(ca_path)
    except Exception:
        verify = True
    try:
        cert_path = cfg.hub_cert_path() if cfg is not None and hasattr(cfg, "hub_cert_path") else None
        key_path = cfg.hub_key_path() if cfg is not None and hasattr(cfg, "hub_key_path") else None
        if cert_path is not None and key_path is not None and Path(cert_path).exists() and Path(key_path).exists():
            cert_tuple = (str(cert_path), str(key_path))
    except Exception:
        cert_tuple = None
    return RootHttpClient(base_url=base_url, verify=verify, cert=cert_tuple), cfg


def _llm_endpoint() -> str:
    override = os.getenv("ADAOS_LLM_ENDPOINT")
    if override:
        return override
    return f"{get_ctx().settings.api_base}/v1/llm/response"


def _llm_models_endpoint() -> str:
    """
    Use the same base as _llm_endpoint (Root LLM proxy), but with /models.

    This ensures we go through the same mtls / token path as /v1/llm/response
    instead of calling upstream APIs directly from the hub.
    """
    override = os.getenv("ADAOS_LLM_MODELS_ENDPOINT")
    if override:
        return override
    base_response = _llm_endpoint()
    # Strip trailing '/response' if present.
    if base_response.endswith("/response"):
        base = base_response.rsplit("/", 1)[0]
    else:
        base = base_response.rstrip("/")
    return f"{base}/models"


def _llm_jobs_endpoint() -> str:
    override = os.getenv("ADAOS_LLM_JOBS_ENDPOINT")
    if override:
        return override.rstrip("/")
    base_response = _llm_endpoint()
    if base_response.endswith("/response"):
        base = base_response.rsplit("/", 1)[0]
    else:
        base = base_response.rstrip("/")
    return f"{base}/jobs"


def _llm_job_endpoint(job_id: str) -> str:
    return f"{_llm_jobs_endpoint().rstrip('/')}/{job_id.strip()}"


def _auth_headers() -> Dict[str, str]:
    token = os.getenv("ADAOS_LLM_TOKEN") or os.getenv("ADAOS_ROOT_TOKEN") or os.getenv("ADAOS_TOKEN") or "dev-local-token"
    headers = {
        "X-AdaOS-Token": token,
        "Content-Type": "application/json",
    }
    try:
        ctx = get_ctx()
    except Exception:
        ctx = None
    settings = getattr(ctx, "settings", None) if ctx is not None else None
    config = getattr(ctx, "config", None) if ctx is not None else None
    subnet_id = str(
        os.getenv("ADAOS_SUBNET_ID")
        or getattr(settings, "subnet_id", None)
        or getattr(config, "subnet_id", None)
        or ""
    ).strip()
    node_id = str(getattr(config, "node_id", None) or "").strip()
    if subnet_id:
        headers["X-AdaOS-Subnet-Id"] = subnet_id
    if node_id:
        headers["X-AdaOS-Node-Id"] = node_id
    return headers


def _identity_headers(ctx: Any | None = None, cfg: Any | None = None) -> Dict[str, str]:
    ctx = ctx if ctx is not None else _current_ctx()
    cfg = cfg if cfg is not None else _current_node_config(ctx)
    settings = getattr(ctx, "settings", None) if ctx is not None else None
    config = getattr(ctx, "config", None) if ctx is not None else None
    subnet_id = str(
        os.getenv("ADAOS_SUBNET_ID")
        or getattr(config, "subnet_id", None)
        or getattr(config, "subnet_id_value", None)
        or getattr(cfg, "subnet_id", None)
        or getattr(cfg, "subnet_id_value", None)
        or getattr(settings, "subnet_id", None)
        or ""
    ).strip()
    node_id = str(
        os.getenv("ADAOS_NODE_ID")
        or getattr(config, "node_id", None)
        or getattr(cfg, "node_id", None)
        or ""
    ).strip()
    headers: Dict[str, str] = {}
    if subnet_id:
        headers["X-AdaOS-Subnet-Id"] = subnet_id
        from adaos.services.ai.queue_visibility import viewer_tag
        tag = viewer_tag(subnet_id)
        if tag:
            headers["X-AdaOS-Inference-Viewer"] = tag
    if node_id:
        headers["X-AdaOS-Node-Id"] = node_id
    return headers


def _root_http_error_code(exc: RootHttpError) -> str:
    if exc.error_code:
        return str(exc.error_code)
    payload = exc.payload
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("code"), str):
            return str(error.get("code") or "")
        detail = payload.get("detail")
        if isinstance(detail, Mapping) and isinstance(detail.get("code"), str):
            return str(detail.get("code") or "")
        for key in ("code", "error"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
    return ""


def _should_retry_llm_proxy(exc: Exception) -> bool:
    if not isinstance(exc, RootHttpError):
        return False
    if int(getattr(exc, "status_code", 0) or 0) in {0, 502, 503, 504}:
        return True
    code = _root_http_error_code(exc)
    if exc.status_code == 421 and code == "llm_viewer_executing_root_required":
        return True
    if code in {"llm_proxy_upstream_failed", "openai_api_key_missing", "unsupported_country_region_territory"}:
        return True
    text = str(exc)
    return (
        "llm_proxy_upstream_failed" in text
        or "unsupported_country_region_territory" in text
        or "openai_api_key_missing" in text
    )


def _legacy_http_enabled() -> bool:
    return bool(os.getenv("ADAOS_LLM_ENDPOINT")) and not _private_legacy_origin()


def _inference_route(operation: str, headers: Mapping[str, str]) -> str:
    if headers.get("X-AdaOS-Inference-Viewer"):
        return f"/v1/hub/llm/{operation}"
    from adaos.services.policy.caller import current_caller

    viewer = current_caller()
    if viewer is not None and viewer.kind == "user":
        raise RootHttpError("The Hub could not bind the inference request to its viewer",
                            status_code=403, error_code="verified_hub_viewer_required")
    return f"/v1/llm/{operation}"


def _check_job_origin(primary: RootHttpClient, origin: str, headers: Mapping[str, str]) -> None:
    if headers.get("X-AdaOS-Inference-Viewer") and origin not in _root_llm_base_urls(primary):
        raise RootHttpError("The job belongs to a Root outside this Hub's configured routes",
                            status_code=421, error_code="llm_viewer_executing_root_required")


def list_llm_models(*, timeout: float | None = None, scope: str | None = None) -> Dict[str, Any]:
    """
    Fetch available LLM models from the Root LLM proxy.
    """
    params = {"scope": scope} if isinstance(scope, str) and scope.strip() else None
    if _legacy_http_enabled() or os.getenv("ADAOS_LLM_MODELS_ENDPOINT"):
        resp = requests.get(_llm_models_endpoint(), headers=_auth_headers(), params=params, timeout=timeout or 30)
        resp.raise_for_status()
        data: Dict[str, Any] = resp.json() if resp.text else {}
        return data

    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    headers = _identity_headers(ctx, cfg)
    base_urls = _root_llm_base_urls(primary)
    last_exc: Exception | None = None
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    for index, base_url in enumerate(base_urls):
        http = (
            primary
            if (primary_base_url and primary_base_url == base_url) or (not primary_base_url and index == 0)
            else RootHttpClient(
                base_url=base_url,
                verify=getattr(primary, "verify", True),
                cert=getattr(primary, "cert", None),
            )
        )
        try:
            raw = http.request(
                "GET",
                "/v1/llm/models",
                params=params,
                headers=headers or None,
                timeout=timeout or 30,
            )
            if isinstance(raw, Mapping):
                return dict(raw)
            if isinstance(raw, list):
                return {"data": list(raw)}
            return {"data": raw}
        except Exception as exc:
            last_exc = exc
            if index + 1 < len(base_urls) and _should_retry_llm_proxy(exc):
                _LOG.warning("root LLM models attempt failed base_url=%s; trying fallback error=%s", base_url, exc)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return {}


def _extract_output_text(payload: Mapping[str, Any]) -> Optional[str]:
    if not payload:
        return None
    meta = payload.get("metadata") or {}
    if isinstance(meta, Mapping):
        direct = meta.get("output_text")
        if isinstance(direct, str):
            return direct
    direct_root = payload.get("output_text")
    if isinstance(direct_root, str):
        return direct_root
    output = payload.get("output")
    if isinstance(output, Iterable):
        chunks: list[str] = []
        for block in output:
            if not isinstance(block, Mapping):
                continue
            for part in block.get("content") or []:
                if not isinstance(part, Mapping):
                    continue
                text_val = part.get("text") or part.get("output_text") or part.get("content")
                if isinstance(text_val, str):
                    chunks.append(text_val)
        if chunks:
            return "".join(chunks)
    return None


def _extract_job_output_text(payload: Mapping[str, Any]) -> Optional[str]:
    direct = _extract_output_text(payload)
    if direct:
        return direct
    response = payload.get("response")
    if isinstance(response, Mapping):
        return _extract_output_text(response)
    return None


def _message_list(messages: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(msg) if msg.get("type") in {"function_call", "function_call_output", "reasoning", "message"}
            else {"role": str(msg.get("role", "user") or "user"),
             "content": msg["content"] if isinstance(msg.get("content"), list) else str(msg.get("content", "") or "")}
            for msg in messages]


def _responses_payload(base_payload: Mapping[str, Any], messages: list[Mapping[str, str]]) -> Dict[str, Any]:
    payload = dict(base_payload)
    instructions: list[str] = []
    input_items: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("type") in {"function_call", "function_call_output", "reasoning", "message"}:
            input_items.append(dict(msg))
            continue
        role = str(msg.get("role") or "user").strip().lower()
        if isinstance(msg.get("content"), list):
            if role != "user":
                raise ValueError("Multimodal input is allowed only as user content")
            parts = []
            for part in msg["content"]:
                if not isinstance(part, Mapping) or part.get("type") not in {"input_text", "input_image"}:
                    raise ValueError("Unsupported multimodal input part")
                parts.append(dict(part))
            input_items.append({"role": "user", "content": parts})
            continue
        content = str(msg.get("content") or "")
        if not content.strip():
            continue
        if role in {"system", "developer"}:
            instructions.append(content.strip())
            continue
        normalized_role = "assistant" if role == "assistant" else "user"
        input_items.append(
            {
                "role": normalized_role,
                "content": [
                    {
                        "type": "output_text" if normalized_role == "assistant" else "input_text",
                        "text": content,
                    }
                ],
            }
        )
    if instructions and not payload.get("instructions"):
        payload["instructions"] = "\n\n".join(instructions)
    payload["input"] = input_items if input_items else ""
    if "max_tokens" in payload and "max_output_tokens" not in payload:
        payload["max_output_tokens"] = payload.pop("max_tokens")
    return payload


def _llm_root_payload(
    messages: Iterable[Mapping[str, str]],
    *,
    model: Optional[str] = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    reasoning: Mapping[str, Any] | None = None,
    text: Mapping[str, Any] | None = None,
    tools: Iterable[Mapping[str, Any]] | None = None,
    tool_choice: str | Mapping[str, Any] | None = None,
    max_tool_calls: int | None = None,
    parallel_tool_calls: bool | None = None,
    request_id: str | None = None,
    stream: bool | None = None,
    prompt_cache_key: str | None = None,
    prompt_cache_retention: str | None = None,
    stream_protocol: str | None = None,
    patch_stream: Mapping[str, Any] | str | bool | None = None,
    profile_scope: str | None = None,
    provider_timeout_s: float | None = None,
    provider_max_attempts: int | None = None,
    generation_plan: Mapping[str, Any] | None = None,
    generation_transport: str = 'root',
) -> tuple[Dict[str, Any], list[Mapping[str, str]]]:
    if generation_transport not in {'root','personal'}:
        raise ValueError('Unknown generation normalization transport')
    normalized_messages = _message_list(messages)
    tools = list(tools) if tools is not None else None
    payload: Dict[str, Any] = {"messages": normalized_messages}
    if provider_timeout_s is not None:
        if isinstance(provider_timeout_s, bool) or not isinstance(provider_timeout_s, (int, float)) or not 30 <= provider_timeout_s <= 900:
            raise ValueError("provider_timeout_s must be between 30 and 900 seconds")
        payload["provider_timeout_ms"] = int(provider_timeout_s * 1000)
    if provider_max_attempts is not None:
        if isinstance(provider_max_attempts, bool) or not isinstance(provider_max_attempts, int) or not 1 <= provider_max_attempts <= 4:
            raise ValueError("provider_max_attempts must be an integer between 1 and 4")
        payload["provider_max_attempts"] = provider_max_attempts
    resolved_model = str(model or os.getenv("ADAOS_LLM_MODEL") or "").strip()
    if resolved_model:
        payload["model"] = resolved_model
    scope = str(profile_scope or "").strip().lower()
    if scope:
        payload["profile_scope"] = scope
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if top_p is not None:
        payload["top_p"] = float(top_p)
    if isinstance(reasoning, Mapping) and reasoning:
        payload["reasoning"] = dict(reasoning)
    if isinstance(text, Mapping) and text:
        payload["text"] = dict(text)
    if tools is not None:
        payload["tools"] = [dict(item) for item in tools]
    if tool_choice is not None:
        payload["tool_choice"] = (
            dict(tool_choice) if isinstance(tool_choice, Mapping) else str(tool_choice)
        )
    if max_tool_calls is not None:
        payload["max_tool_calls"] = int(max_tool_calls)
    if parallel_tool_calls is not None:
        payload["parallel_tool_calls"] = bool(parallel_tool_calls)
    req_id = str(request_id or "").strip()
    if req_id:
        payload["request_id"] = req_id
    if stream is not None:
        payload["stream"] = bool(stream)
    cache_key = str(prompt_cache_key or "").strip()
    if cache_key:
        payload["prompt_cache_key"] = cache_key
    cache_retention = str(prompt_cache_retention or "").strip()
    if cache_retention:
        payload["prompt_cache_retention"] = cache_retention
    protocol = str(stream_protocol or "").strip().lower()
    if protocol:
        payload["stream_protocol"] = protocol
    if patch_stream is not None:
        if isinstance(patch_stream, Mapping):
            payload["patch_stream"] = dict(patch_stream)
        else:
            payload["patch_stream"] = patch_stream
    # Only typed Builder carriers opt into platform-fact admission. Generic LLM
    # requests keep their original shape and do not gain Builder authority.
    from adaos.services.contract_context_admission import current_component_input_scope, workspace_generation_scope
    contract_scope = current_component_input_scope()
    workspace_scope = workspace_generation_scope(normalized_messages, generation_plan)
    if workspace_scope:
        if contract_scope and (contract_scope["snapshot"] != workspace_scope["snapshot"]
                               or contract_scope.get("required_ids") != workspace_scope["required_ids"]):
            from adaos.services.contract_context_admission import ContractInputRejected
            raise ContractInputRejected([{"code": "contract.workspace_snapshot_conflict"}])
        contract_scope = workspace_scope
    builder_contract = contract_scope is not None
    for message in normalized_messages:
        try:
            carrier = json.loads(message.get('content', ''))
        except (ValueError, TypeError):
            continue
        if not isinstance(carrier, dict):
            continue
        if 'platform_contracts' in carrier:
            builder_contract = True
        stable = carrier.get('stable_builder_context') or {}
        context = carrier.get('context') or {}
        if (isinstance(stable, dict) and isinstance(stable.get('semantic_invariants'), dict)
                and stable['semantic_invariants'].get('contract') == 'adaos.builder.semantic_prototype_candidate.v2'):
            builder_contract = True
        if isinstance(context, dict) and context.get('schema') == 'adaos.builder.semantic_op_context.v1':
            builder_contract = True
    if builder_contract:
        from adaos.services.contract_context_admission import prepare_component_input
        from adaos.services.ui_component_contracts import project_component_contract
        from adaos.services.context_control import ContextControlService
        snapshot = contract_scope['snapshot'] if contract_scope else project_component_contract()
        required_ids = contract_scope.get('required_ids') if contract_scope else None
        payload, _contract_admission = prepare_component_input(payload, snapshot=snapshot, required_ids=required_ids)
        normalized_messages = payload['messages']
        from adaos.services.builder.generation_plan import admit_generation_input
        admit_generation_input(normalized_messages, model=model, text=text, reasoning=reasoning,
                               tools=tools, tool_choice=tool_choice, transport=generation_transport, plan=generation_plan)
        payload = _responses_payload(payload, normalized_messages)
        ContextControlService().admit_model_input(payload, snapshot=snapshot,
            required_ids=_contract_admission['required_closure'], run_ref='llm-request:' + str(request_id)
            if request_id else None)
        return payload, normalized_messages
    from adaos.services.builder.generation_plan import admit_generation_input
    admit_generation_input(normalized_messages, model=model, text=text, reasoning=reasoning,
                           tools=tools, tool_choice=tool_choice, transport=generation_transport, plan=generation_plan)
    return _responses_payload(payload, normalized_messages), normalized_messages


def _root_http_for_base(primary: RootHttpClient, primary_base_url: str, base_url: str, index: int) -> RootHttpClient:
    if (primary_base_url and primary_base_url == base_url) or (not primary_base_url and index == 0):
        return primary
    return RootHttpClient(
        base_url=base_url,
        verify=getattr(primary, "verify", True),
        cert=getattr(primary, "cert", None),
    )


def _llm_proxy_protocol(data: Dict[str, Any], *, base_url: str, fallback: bool, attempts: list[dict[str, Any]]) -> None:
    protocol = data.setdefault("_protocol", {})
    if isinstance(protocol, dict):
        protocol["llm_proxy"] = {
            "base_url": base_url,
            "fallback": fallback,
            "attempts": list(attempts),
        }


def report_codex_usage(
    event: Mapping[str, Any],
    *,
    root_base_url: str | None = None,
    timeout: float | None = None,
) -> Dict[str, Any]:
    """
    Report Codex/Builder token usage to the root economic plane.

    The caller should pass provider-reported tokens when available. Estimated
    token counts are accepted, but must be marked with accuracy="estimated".
    """
    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    headers = _identity_headers(ctx, cfg)
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    target_base_url = _normalize_root_base_url(root_base_url) or primary_base_url
    http = _root_http_for_base(primary, primary_base_url, target_base_url, 0)
    payload = dict(event)
    payload.setdefault("schema", "adaos.root_mgmnt.codex_usage_event.v1")
    raw = http.request(
        "POST",
        "/v1/hub/economic/codex/usage",
        json=payload,
        headers=headers or None,
        timeout=timeout or 4.0,
    )
    return dict(raw) if isinstance(raw, Mapping) else {"ok": True, "result": raw}


def send_response(
    messages: Iterable[Mapping[str, str]],
    *,
    model: Optional[str] = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    reasoning: Mapping[str, Any] | None = None,
    text: Mapping[str, Any] | None = None,
    tools: Iterable[Mapping[str, Any]] | None = None,
    tool_choice: str | Mapping[str, Any] | None = None,
    max_tool_calls: int | None = None,
    parallel_tool_calls: bool | None = None,
    request_id: str | None = None,
    stream: bool | None = None,
    prompt_cache_key: str | None = None,
    prompt_cache_retention: str | None = None,
    stream_protocol: str | None = None,
    patch_stream: Mapping[str, Any] | str | bool | None = None,
    profile_scope: str | None = None,
    timeout: float | None = None,
    prefer_global: bool = False,
    spend_scope: str | None = None,
    spend_run_id: str | None = None,
    spend_reserve_usd: float | None = None,
    generation_plan: Mapping[str, Any] | None = None,
    durable: bool = False,
    on_admission: Callable[[Mapping[str, Any]], None] | None = None,
    cancelled: threading.Event | None = None,
) -> Dict[str, Any]:
    """
    Send a message batch to the Root LLM proxy (Responses API wrapper).

    Returns dict with raw response plus convenience "output_text" field.
    """
    if generation_plan is None:
        from adaos.services.conversation_images import with_turn_images

        messages = with_turn_images(messages)
    if spend_scope or durable or on_admission is not None:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Inference was cancelled before submission")
        # A budgeted synchronous caller uses the same durable attempt owner;
        # no legacy direct-response path can bypass its reservation boundary.
        job = submit_response_job(messages, model=model, temperature=temperature, max_tokens=max_tokens,
            top_p=top_p, reasoning=reasoning, text=text, tools=tools, tool_choice=tool_choice,
            max_tool_calls=max_tool_calls, parallel_tool_calls=parallel_tool_calls, request_id=request_id,
            stream=stream, prompt_cache_key=prompt_cache_key, prompt_cache_retention=prompt_cache_retention,
            stream_protocol=stream_protocol, patch_stream=patch_stream, profile_scope=profile_scope,
            timeout=timeout, spend_scope=spend_scope, spend_run_id=spend_run_id, spend_reserve_usd=spend_reserve_usd,
            generation_plan=generation_plan)
        admission = job.get('context_admission')
        if on_admission is not None:
            on_admission(job)
        if job.get('status') not in ('succeeded', 'failed', 'cancelled', 'canceled'):
            observer = {}
            if on_admission is not None:
                observer['on_admission'] = on_admission
            if cancelled is not None:
                observer['cancelled'] = cancelled
            while True:
                try:
                    job = wait_response_job(job['job_id'], base_url=job.get('_client', {}).get('base_url'),
                                            timeout_s=timeout or 600, **observer)
                    break
                except LlmJobWaitTimeout as exc:
                    # The HTTP observation budget can expire many times while a
                    # verified conversation waits. Poll the same paid operation.
                    if not (durable and on_admission and exc.observation.get('root_status') in ('running', 'queued')
                            and exc.observation.get('reason') == 'wait_budget_exhausted'):
                        raise
        if durable and job.get('status') in ('failed', 'cancelled', 'canceled'):
            error = job.get('error')
            code = error.get('error') if isinstance(error, Mapping) else None
            if job.get('recovery_required') is True or code == 'llm_outcome_unknown':
                raise RootHttpError("Root is reconciling the dispatched request", status_code=409, error_code='llm_outcome_unknown')
            if code == 'llm_cancelled' or job['status'] in ('cancelled', 'canceled'):
                raise InterruptedError("Inference cancelled")
            status = error.get('status') if isinstance(error, Mapping) else None
            raise RootHttpError("Root inference failed", status_code=status if type(status) is int else 502,
                                error_code=code if isinstance(code, str) else 'llm_job_failed')
        return {**job, **({'context_admission': admission} if admission else {})}
    root_payload, normalized_messages = _llm_root_payload(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        top_p=top_p,
        reasoning=reasoning,
        text=text,
        tools=tools,
        tool_choice=tool_choice,
        max_tool_calls=max_tool_calls,
        parallel_tool_calls=parallel_tool_calls,
        request_id=request_id,
        stream=stream,
        prompt_cache_key=prompt_cache_key,
        prompt_cache_retention=prompt_cache_retention,
        stream_protocol=stream_protocol,
        patch_stream=patch_stream,
        profile_scope=profile_scope,
        generation_plan=generation_plan,
    )

    from adaos.services.builder.generation_plan import admit_generation_input
    context_admission = admit_generation_input(normalized_messages, model=model, text=text, reasoning=reasoning,
        tools=root_payload.get('tools'), tool_choice=tool_choice, transport='root', plan=generation_plan)
    if context_admission:
        from adaos.services.builder_context import digest
        context_admission['adapter_input_digest'] = digest(root_payload)

    def with_admission(value):
        return {**value, **({'context_admission': context_admission} if context_admission else {})}

    if _legacy_http_enabled():
        resp = requests.post(_llm_endpoint(), json=root_payload, headers=_auth_headers(), timeout=timeout or 45)
        resp.raise_for_status()
        data: Dict[str, Any] = resp.json() if resp.text else {}
        data["output_text"] = _extract_output_text(data)
        return with_admission(data)

    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    headers = _identity_headers(ctx, cfg)
    base_urls = _root_llm_base_urls(primary, prefer_global=prefer_global)
    last_exc: Exception | None = None
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    attempts: list[dict[str, Any]] = []
    for index, base_url in enumerate(base_urls):
        http = _root_http_for_base(primary, primary_base_url, base_url, index)
        try:
            raw = http.request(
                "POST",
                _inference_route("response", headers),
                json=root_payload,
                headers=headers or None,
                timeout=timeout or 45,
            )
            data = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
            _llm_proxy_protocol(data, base_url=base_url, fallback=index > 0, attempts=attempts)
            data["output_text"] = _extract_output_text(data)
            return with_admission(data)
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, RootHttpError):
                status_code = int(getattr(exc, "status_code", 0) or 0)
                error_label = _root_http_error_code(exc) or (
                    f"http_{status_code}" if status_code else type(exc).__name__
                )
            else:
                error_label = type(exc).__name__
            attempts.append({"base_url": base_url, "error": error_label})
            if index + 1 < len(base_urls) and _should_retry_llm_proxy(exc):
                _LOG.warning("root LLM attempt failed base_url=%s; trying fallback error=%s", base_url, exc)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    data: Dict[str, Any] = {}
    data["output_text"] = _extract_output_text(data)
    return with_admission(data)


def submit_response_job(
    messages: Iterable[Mapping[str, str]],
    *,
    model: Optional[str] = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    reasoning: Mapping[str, Any] | None = None,
    text: Mapping[str, Any] | None = None,
    tools: Iterable[Mapping[str, Any]] | None = None,
    tool_choice: str | Mapping[str, Any] | None = None,
    max_tool_calls: int | None = None,
    parallel_tool_calls: bool | None = None,
    request_id: str | None = None,
    stream: bool | None = None,
    prompt_cache_key: str | None = None,
    prompt_cache_retention: str | None = None,
    stream_protocol: str | None = None,
    patch_stream: Mapping[str, Any] | str | bool | None = None,
    profile_scope: str | None = None,
    provider_timeout_s: float | None = None,
    provider_max_attempts: int | None = None,
    timeout: float | None = None,
    spend_scope: str | None = None,
    spend_run_id: str | None = None,
    spend_reserve_usd: float | None = None,
    generation_plan: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """
    Submit a Responses API request as an asynchronous Root LLM job.

    Returns the job envelope. If Root already has a cached response for
    request_id, the returned job can be immediately "succeeded".
    """
    submit_started = time.perf_counter()
    root_payload, admitted_messages = _llm_root_payload(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        top_p=top_p,
        reasoning=reasoning,
        text=text,
        tools=tools,
        tool_choice=tool_choice,
        max_tool_calls=max_tool_calls,
        parallel_tool_calls=parallel_tool_calls,
        request_id=request_id,
        stream=stream,
        prompt_cache_key=prompt_cache_key,
        prompt_cache_retention=prompt_cache_retention,
        stream_protocol=stream_protocol,
        patch_stream=patch_stream,
        profile_scope=profile_scope,
        provider_timeout_s=provider_timeout_s,
        provider_max_attempts=provider_max_attempts,
        generation_plan=generation_plan,
    )
    from adaos.services.builder.generation_plan import admit_generation_input
    admission = admit_generation_input(admitted_messages, model=model, text=text, reasoning=reasoning,
        tools=root_payload.get('tools'), tool_choice=tool_choice, transport='root', plan=generation_plan)
    result = _submit_budgeted_root_job(root_payload, request_id=request_id, timeout=timeout, submit_started=submit_started,
        spend_scope=spend_scope, spend_run_id=spend_run_id, spend_reserve_usd=spend_reserve_usd)
    if admission:
        from adaos.services.builder_context import digest
        admission['adapter_input_digest'] = digest(root_payload)
        result = {**result, 'context_admission': admission}
    return result


def submit_image_job(*, request_id: str, model: str, prompt: str, size: str = "1024x1024",
                     quality: str = "low", output_format: str = "png", background: str = "opaque",
                     timeout: float | None = None, spend_scope: str | None = None,
                     spend_run_id: str | None = None, spend_reserve_usd: float | None = None) -> Dict[str, Any]:
    """Submit one image to the same subscribed durable Root broker.

    The image model is explicit, never inferred from a text-generation profile.
    Reusing request_id recovers the same request; it is not a new paid attempt.
    """
    if not isinstance(model, str) or not re.fullmatch(r"gpt-image-[a-z0-9.-]+", model):
        raise ValueError("An explicit GPT Image model is required")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("A bounded stable image request_id is required")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > 32000:
        raise ValueError("Image prompt must contain 1..32000 UTF-8 bytes")
    if (size not in {"1024x1024", "1536x1024", "1024x1536", "auto"}
            or quality not in {"low", "medium", "high", "auto"}
            or output_format not in {"png", "jpeg", "webp"}
            or background not in {"opaque", "transparent", "auto"}
            or (background == "transparent" and output_format == "jpeg")):
        raise ValueError("Invalid image output parameters")
    payload = {"api": "images.generate", "model": model, "request_id": request_id,
               "image": {"prompt": prompt, "size": size, "quality": quality,
                         "output_format": output_format, "background": background}}
    return _submit_budgeted_root_job(payload, request_id=request_id, timeout=timeout, submit_started=time.perf_counter(),
        spend_scope=spend_scope, spend_run_id=spend_run_id, spend_reserve_usd=spend_reserve_usd)


def submit_image_edit_job(*, request_id: str, model: str, prompt: str,
                          images: list[dict[str, str]], mask: dict[str, str] | None = None,
                          size: str = "1024x1024", quality: str = "high",
                          output_format: str = "png", background: str = "opaque",
                          timeout: float | None = None, spend_scope: str | None = None,
                          spend_run_id: str | None = None, spend_reserve_usd: float | None = None) -> Dict[str, Any]:
    """Edit supplied images through the owned, durable Root image contract.

    Inputs are bounded inline references, never provider credentials or arbitrary
    remote URLs. Reuse request_id when recovering an uncertain submission.
    """
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("A bounded stable image request_id is required")
    image = _validated_image_edit(model=model, prompt=prompt, images=images, mask=mask,
        size=size, quality=quality, output_format=output_format, background=background)
    return _submit_budgeted_root_job({"api": "images.edit", "model": model, "request_id": request_id, "image": image},
        request_id=request_id, timeout=timeout, submit_started=time.perf_counter(),
        spend_scope=spend_scope, spend_run_id=spend_run_id, spend_reserve_usd=spend_reserve_usd)


def lookup_image_job(*, request_id: str, model: str, prompt: str,
                     images: list[dict[str, str]] | None = None, mask: dict[str, str] | None = None,
                     size: str = "1024x1024", quality: str = "low", output_format: str = "png",
                     background: str = "opaque", timeout: float = 30,
                     spend_scope: str | None = None, spend_run_id: str | None = None,
                     spend_reserve_usd: float | None = None) -> Dict[str, Any] | None:
    """Recover an existing Root job by its exact saved input; never submit.

    A missing reply to POST /jobs does not imply that the provider job is absent.
    Root verifies the request identity and input digest on this read-only route.
    Absence on all configured roots remains unresolved; no new reservation or
    provider request is created here.
    """
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("A bounded stable image request_id is required")
    if images is not None:
        image = _validated_image_edit(model=model, prompt=prompt, images=images, mask=mask,
            size=size, quality=quality, output_format=output_format, background=background)
        api = "images.edit"
    else:
        if mask is not None:
            raise ValueError("An image edit mask requires source images")
        image = dict(prompt=prompt, size=size, quality=quality, output_format=output_format, background=background)
        api = "images.generate"
    payload = dict(api=api, model=model, request_id=request_id, image=image)
    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    headers = _identity_headers(ctx, cfg)
    primary_base = _normalize_root_base_url(getattr(primary, "base_url", None))
    bases = _root_llm_base_urls(primary, prefer_global=_env_enabled("ADAOS_ROOT_LLM_PREFER_GLOBAL", True))
    last_error = None
    for index, base in enumerate(bases):
        http = _root_http_for_base(primary, primary_base, base, index)
        try:
            raw = http.request("POST", _inference_route("jobs/lookup", headers), json=payload,
                               headers=headers or None, timeout=timeout)
        except Exception as exc:
            if isinstance(exc, RootHttpError) and getattr(exc, "status_code", None) == 404:
                continue
            if not _should_retry_llm_proxy(exc):
                raise
            last_error = exc
            continue
        data = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
        if not data.get("job_id"):
            raise ValueError("Root lookup did not return a durable image job")
        if data.get("request_id") not in (None, request_id):
            raise ValueError("Root lookup returned a different image request")
        _llm_proxy_protocol(data, base_url=base, fallback=index > 0, attempts=[])
        data.setdefault("_client", {}).update(base_url=base, recovered_by_lookup=True)
        if spend_scope:
            from adaos.services.builder.spend_ledger import BuilderSpendLedger
            try:
                # Join only the retained reservation; lookup never reserves.
                BuilderSpendLedger().link_job(request_id, job_id=data["job_id"], provider_base=base)
            except Exception as exc:
                data["_client"]["spend_reconciliation_error"] = type(exc).__name__
        _observe_job_spend(data, base)
        return data
    if last_error is not None:
        raise last_error
    return None


def _validated_image_edit(*, model, prompt, images, mask=None, size="1024x1024", quality="high", output_format="png", background="opaque"):
    """Pure validation shared by SDK preflight and the actual submission."""
    if not re.fullmatch(r"gpt-image-[a-z0-9.-]+", str(model or "")):
        raise ValueError("An explicit GPT Image model is required")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > 32000:
        raise ValueError("Image prompt must contain 1..32000 UTF-8 bytes")
    from adaos.sdk.llm.images import edit_limits
    limits = edit_limits(model)
    modern = limits["custom_sizes"]
    dimensions = re.fullmatch(r"(\d+)x(\d+)", size)
    if size not in {"1024x1024", "1536x1024", "1024x1536"}:
        if not modern or dimensions is None:
            raise ValueError("Unsupported edit size")
        width, height = map(int, dimensions.groups())
        if min(width, height) <= 0 or max(width, height) > limits["max_edge"] or width % limits["dimension_multiple"] or height % limits["dimension_multiple"] or not limits["min_pixels"] <= width * height <= limits["max_pixels"] or max(width, height) > limits["max_aspect_ratio"] * min(width, height):
            raise ValueError("Edit size exceeds model pixel, edge or aspect limits")
    qualities = set(limits["qualities"])
    if quality not in qualities or output_format not in {"png", "jpeg", "webp"} or background not in {"opaque", "transparent"} or (background == "transparent" and output_format == "jpeg"):
        raise ValueError("Invalid image edit output parameters")
    if not isinstance(images, list) or not 1 <= len(images) <= 16:
        raise ValueError("Image edit requires 1..16 image references")
    references = [*images, *([mask] if mask is not None else [])]
    encoded_bytes = 0
    first_size = None
    from PIL import Image
    for index, reference in enumerate(references):
        if not isinstance(reference, dict) or set(reference) != {"image_url"}:
            raise ValueError("Image edit accepts inline image_url references only")
        value = reference.get("image_url")
        match = re.fullmatch(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", str(value or ""))
        if not match or (mask is not None and index == len(images) and match.group(1) != "png"):
            raise ValueError("Invalid inline image or PNG mask")
        encoded_bytes += len(value)
        if encoded_bytes > 16 * 1024 * 1024:
            raise ValueError("Image edit references exceed the Root 16 MiB bound")
        try:
            raw = base64.b64decode(match.group(2), validate=True)
            with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as source:
                if source.format.lower() != match.group(1) or getattr(source, 'n_frames', 1) != 1:
                    raise ValueError("Reference must be a single image of its declared format")
                if first_size is None:
                    first_size = source.size
                if mask is not None and index == len(images) and (source.size != first_size or 'A' not in source.getbands()):
                    raise ValueError("PNG mask must have alpha and match the first image dimensions")
                source.verify()
        except (ValueError, OSError, base64.binascii.Error, Image.DecompressionBombError) as exc:
            raise ValueError("Invalid source image or edit mask") from exc
    image = {"prompt": prompt, "images": images, "size": size, "quality": quality,
             "output_format": output_format, "background": background}
    if mask is not None:
        image["mask"] = mask
    return image


def _submit_budgeted_root_job(payload, *, request_id, timeout, submit_started,
                              spend_scope=None, spend_run_id=None, spend_reserve_usd=None):
    ledger = reservation = None
    if spend_scope:
        import hashlib
        from adaos.services.builder.spend_ledger import BuilderSpendLedger
        ledger = BuilderSpendLedger()
        exact_input = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        from adaos.sdk.llm.errors import SubmissionNotAdmitted
        try:
            reservation = ledger.reserve(spend_scope, request_id=request_id, run_id=spend_run_id or request_id,
                input_digest='sha256:' + hashlib.sha256(exact_input.encode()).hexdigest(), reserve_usd=spend_reserve_usd)
        except ValueError as exc:
            if str(exc) != 'builder_usd_reservation_limit':
                raise
            raise SubmissionNotAdmitted(str(exc), request_id=request_id) from exc
        if reservation is None:
            raise SubmissionNotAdmitted('Explicit spend_scope has no authorized USD account', request_id=request_id)
    # An ambiguous submit failure deliberately leaves the reservation held.
    result = _submit_root_job(payload, request_id=request_id, timeout=timeout, submit_started=submit_started)
    if reservation:
        base = result.get('_client', {}).get('base_url')
        job_id = result.get('job_id') or result.get('id')
        if not base or not job_id:
            raise RuntimeError('Budgeted submission returned no durable provider job ownership; reserve retained')
        ledger.link_job(request_id, job_id=job_id, provider_base=base)
        _observe_job_spend(result, base)
        result.setdefault('_client', {})['spend'] = ledger.snapshot(spend_scope, run_id=spend_run_id or request_id)
    return result


def _observe_job_spend(job, base_url):
    from adaos.services.builder.spend_ledger import BuilderSpendLedger
    from adaos.services.runtime_paths import current_state_dir
    if not (Path(current_state_dir()) / 'builder' / 'spend.sqlite3').is_file():
        return
    try:
        BuilderSpendLedger().observe_job(job, provider_base=base_url)
    except Exception as exc:
        # Provider output remains recoverable. A failed join never releases its
        # reservation or conceals the fact that accounting is still incomplete.
        job.setdefault('_client', {})['spend_reconciliation_error'] = type(exc).__name__
        _LOG.warning('Root spend observation remains unresolved job_id=%s error=%s', job.get('job_id'), type(exc).__name__)


def _submit_root_job(root_payload: Mapping[str, Any], *, request_id: str | None,
                     timeout: float | None, submit_started: float) -> Dict[str, Any]:
    payload_bytes = _json_size_bytes(root_payload)
    if _legacy_http_enabled():
        legacy_started = time.perf_counter()
        resp = requests.post(_llm_jobs_endpoint(), json=root_payload, headers=_auth_headers(), timeout=timeout or 15)
        resp.raise_for_status()
        data: Dict[str, Any] = resp.json() if resp.text else {}
        data["output_text"] = _extract_job_output_text(data)
        data.setdefault("_client", {})["base_url"] = _llm_jobs_endpoint().rsplit("/v1/llm/jobs", 1)[0]
        _LOG.debug(
            "root LLM job submit legacy completed request_id=%s endpoint=%s payload_bytes=%d duration_ms=%.1f total_ms=%.1f status=%s job_id=%s",
            str(request_id or ""),
            _llm_jobs_endpoint(),
            payload_bytes,
            (time.perf_counter() - legacy_started) * 1000.0,
            (time.perf_counter() - submit_started) * 1000.0,
            str(data.get("status") or ""),
            str(data.get("job_id") or ""),
        )
        return data

    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    headers = _identity_headers(ctx, cfg)
    base_urls = _root_llm_base_urls(
        primary,
        prefer_global=_env_enabled("ADAOS_ROOT_LLM_PREFER_GLOBAL", True),
    )
    last_exc: Exception | None = None
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    attempts: list[dict[str, Any]] = []
    trace_attempts: list[dict[str, Any]] = []
    _LOG.debug(
        "root LLM job submit start request_id=%s base_urls=%s primary=%s timeout_s=%s payload_bytes=%d",
        str(request_id or ""),
        base_urls,
        primary_base_url,
        str(timeout or 15),
        payload_bytes,
    )
    for index, base_url in enumerate(base_urls):
        attempt_started: float | None = None
        http = _root_http_for_base(primary, primary_base_url, base_url, index)
        if index + 1 < len(base_urls):
            cached = _ROOT_LLM_HEALTH_CACHE.get(base_url)
            if cached is not None:
                expires_at, cached_ok, cached_detail = cached
                if expires_at > time.monotonic() and not cached_ok:
                    attempts.append(
                        {
                            "base_url": base_url,
                            "error": "recent_submit_unhealthy",
                            "detail": cached_detail,
                        }
                    )
                    trace_attempts.append(
                        {
                            "base_url": base_url,
                            "phase": "cached_skip",
                            "ok": False,
                            "detail": cached_detail,
                        }
                    )
                    continue
        # Only preflight the configured primary root before falling back away
        # from it. When ADAOS_ROOT_LLM_PREFER_GLOBAL puts the global root first,
        # the submit itself is the cheapest and most accurate health probe; a
        # transient /v1/health timeout must not force a large LLM payload onto a
        # slower regional relay.
        should_probe_health = (
            index + 1 < len(base_urls)
            and primary_base_url
            and base_url == primary_base_url
            and _env_enabled("ADAOS_ROOT_LLM_HEALTHCHECK_PRIMARY", True)
        )
        if should_probe_health:
            health_started = time.perf_counter()
            healthy, health_detail = _root_llm_health_probe(http, base_url)
            health_ms = (time.perf_counter() - health_started) * 1000.0
            trace_attempts.append(
                {
                    "base_url": base_url,
                    "phase": "health",
                    "ok": bool(healthy),
                    "duration_ms": round(health_ms, 1),
                    "detail": health_detail,
                }
            )
            _LOG.debug(
                "root LLM job health request_id=%s base_url=%s ok=%s duration_ms=%.1f detail=%s",
                str(request_id or ""),
                base_url,
                bool(healthy),
                health_ms,
                health_detail,
            )
            if not healthy:
                attempts.append(
                    {
                        "base_url": base_url,
                        "error": "root_health_unavailable",
                        "detail": health_detail,
                    }
                )
                _LOG.warning(
                    "root LLM job submit skipped unhealthy base_url=%s; trying fallback detail=%s",
                    base_url,
                    health_detail,
                )
                continue
        try:
            attempt_started = time.perf_counter()
            raw = http.request(
                "POST",
                _inference_route("jobs", headers),
                json=root_payload,
                headers=headers or None,
                timeout=timeout or 15,
            )
            attempt_ms = (time.perf_counter() - attempt_started) * 1000.0
            data = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
            _llm_proxy_protocol(data, base_url=base_url, fallback=index > 0, attempts=attempts)
            client_meta = data.setdefault("_client", {})
            client_meta["base_url"] = base_url
            client_meta["fallback"] = index > 0
            client_meta["payload_bytes"] = payload_bytes
            client_meta["attempt_ms"] = round(attempt_ms, 1)
            client_meta["total_ms"] = round((time.perf_counter() - submit_started) * 1000.0, 1)
            client_meta["attempts"] = list(attempts)
            client_meta["trace_attempts"] = list(trace_attempts) + [
                {
                    "base_url": base_url,
                    "phase": "submit",
                    "ok": True,
                    "duration_ms": round(attempt_ms, 1),
                    "status": str(data.get("status") or ""),
                }
            ]
            data["output_text"] = _extract_job_output_text(data)
            _LOG.debug(
                "root LLM job submit completed request_id=%s base_url=%s fallback=%s attempt_ms=%.1f total_ms=%.1f status=%s job_id=%s attempts=%s",
                str(request_id or ""),
                base_url,
                index > 0,
                attempt_ms,
                (time.perf_counter() - submit_started) * 1000.0,
                str(data.get("status") or ""),
                str(data.get("job_id") or ""),
                attempts,
            )
            return data
        except Exception as exc:
            attempt_ms = (time.perf_counter() - attempt_started) * 1000.0 if attempt_started is not None else -1.0
            last_exc = exc
            if isinstance(exc, RootHttpError):
                status_code = int(getattr(exc, "status_code", 0) or 0)
                error_label = _root_http_error_code(exc) or (
                    f"http_{status_code}" if status_code else type(exc).__name__
                )
            else:
                error_label = type(exc).__name__
            attempts.append({"base_url": base_url, "error": error_label})
            if isinstance(exc, RootHttpError) and exc.status_code == 421 and error_label == "llm_viewer_executing_root_required":
                # The relay attested that it refused this request before admission.
                # A configured executing Root can accept the same viewer and request.
                if index + 1 < len(base_urls):
                    continue
                raise
            if index + 1 < len(base_urls) and _should_retry_llm_proxy(exc):
                _mark_root_llm_submit_unhealthy(base_url, str(exc))
            trace_attempts.append(
                {
                    "base_url": base_url,
                    "phase": "submit",
                    "ok": False,
                    "duration_ms": round(attempt_ms, 1),
                    "error": error_label,
                    "detail": str(exc),
                }
            )
            _LOG.warning(
                "root LLM job submit attempt failed request_id=%s base_url=%s fallback=%s attempt_ms=%.1f total_ms=%.1f error=%s detail=%s",
                str(request_id or ""),
                base_url,
                index > 0,
                attempt_ms,
                (time.perf_counter() - submit_started) * 1000.0,
                error_label,
                exc,
            )
            if (isinstance(exc, RootHttpError) and exc.status_code == 404 and not exc.error_code
                    and headers.get("X-AdaOS-Inference-Viewer") and isinstance(exc.payload, str)):
                missing = "Cannot POST /v1/hub/llm/jobs"
                if exc.payload.strip() == missing or f"<pre>{missing}</pre>" in exc.payload:
                    raise RootHttpError("Root does not support private inference job submission",
                                        status_code=404, error_code="llm_viewer_route_unavailable") from exc
            if _should_retry_llm_proxy(exc):
                if request_id:
                    recovery_started = time.perf_counter()
                    recovery_timeout = max(1.0, min(float(timeout or 15), 10.0))
                    try:
                        raw_recovered = http.request(
                            "POST",
                            _inference_route("jobs/lookup", headers),
                            json=root_payload,
                            headers=headers or None,
                            timeout=recovery_timeout,
                        )
                        recovery_ms = (time.perf_counter() - recovery_started) * 1000.0
                        data = dict(raw_recovered) if isinstance(raw_recovered, Mapping) else {"result": raw_recovered}
                        _llm_proxy_protocol(data, base_url=base_url, fallback=index > 0, attempts=attempts)
                        client_meta = data.setdefault("_client", {})
                        client_meta["base_url"] = base_url
                        client_meta["fallback"] = index > 0
                        client_meta["payload_bytes"] = payload_bytes
                        client_meta["attempt_ms"] = round(attempt_ms, 1)
                        client_meta["recovery_ms"] = round(recovery_ms, 1)
                        client_meta["total_ms"] = round((time.perf_counter() - submit_started) * 1000.0, 1)
                        client_meta["attempts"] = list(attempts)
                        client_meta["recovered_after_submit_error"] = True
                        client_meta["trace_attempts"] = list(trace_attempts) + [
                            {
                                "base_url": base_url,
                                "phase": "submit_recovery",
                                "ok": True,
                                "duration_ms": round(recovery_ms, 1),
                                "status": str(data.get("status") or ""),
                                "job_id": str(data.get("job_id") or ""),
                            }
                        ]
                        data["output_text"] = _extract_job_output_text(data)
                        _LOG.warning(
                            "root LLM job submit recovered request_id=%s base_url=%s fallback=%s recovery_ms=%.1f total_ms=%.1f status=%s job_id=%s",
                            str(request_id or ""),
                            base_url,
                            index > 0,
                            recovery_ms,
                            (time.perf_counter() - submit_started) * 1000.0,
                            str(data.get("status") or ""),
                            str(data.get("job_id") or ""),
                        )
                        return data
                    except Exception as recovery_exc:
                        recovery_ms = (time.perf_counter() - recovery_started) * 1000.0
                        if isinstance(recovery_exc, RootHttpError):
                            recovery_status = int(getattr(recovery_exc, "status_code", 0) or 0)
                            recovery_label = _root_http_error_code(recovery_exc) or (
                                f"http_{recovery_status}" if recovery_status else type(recovery_exc).__name__
                            )
                        else:
                            recovery_label = type(recovery_exc).__name__
                        trace_attempts.append(
                            {
                                "base_url": base_url,
                                "phase": "submit_recovery",
                                "ok": False,
                                "duration_ms": round(recovery_ms, 1),
                                "error": recovery_label,
                                "detail": str(recovery_exc),
                            }
                        )
                        _LOG.warning(
                            "root LLM job submit recovery failed request_id=%s base_url=%s recovery_ms=%.1f error=%s detail=%s",
                            str(request_id or ""),
                            base_url,
                            recovery_ms,
                            recovery_label,
                            recovery_exc,
                        )
                if index + 1 < len(base_urls):
                    _LOG.warning("root LLM job submit failed base_url=%s; trying fallback error=%s", base_url, exc)
                    continue
            raise
    if last_exc is not None:
        raise last_exc
    return {}


def get_response_job(
    job_id: str,
    *,
    base_url: str | None = None,
    timeout: float | None = None,
    _poll_http: Any | None = None,
    _poll_cfg: Any | None = None,
) -> Dict[str, Any]:
    """
    Read a Root LLM job status. Use base_url from submit_response_job["_client"]
    when available so polling stays on the root that owns the job.
    """
    job_id = str(job_id or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,150}", job_id) or job_id in {".", ".."}:
        raise ValueError("A valid inference job ID is required")
    if _legacy_http_enabled() and not base_url and _poll_http is None:
        resp = requests.get(_llm_job_endpoint(job_id), headers=_auth_headers(), timeout=timeout or 15)
        resp.raise_for_status()
        data: Dict[str, Any] = resp.json() if resp.text else {}
        data["output_text"] = _extract_job_output_text(data)
        return data

    ctx = _current_ctx()
    if _poll_http is None:
        primary, cfg = _root_http_client(ctx)
    else:
        primary, cfg = _poll_http, _poll_cfg
    headers = _identity_headers(ctx, cfg)
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    if base_url:
        _check_job_origin(primary, _normalize_root_base_url(base_url), headers)
    base_urls = [_normalize_root_base_url(base_url)] if base_url else _root_llm_base_urls(primary)
    base_urls = [item for item in base_urls if item]
    last_exc: Exception | None = None
    attempts: list[dict[str, Any]] = []
    for index, candidate_base_url in enumerate(base_urls):
        http = _root_http_for_base(primary, primary_base_url, candidate_base_url, index)
        try:
            raw = http.request(
                "GET",
                _inference_route(f"jobs/{job_id}", headers),
                headers=headers or None,
                timeout=timeout or 15,
            )
            data = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
            _llm_proxy_protocol(data, base_url=candidate_base_url, fallback=index > 0, attempts=attempts)
            data.setdefault("_client", {})["base_url"] = candidate_base_url
            data["output_text"] = _extract_job_output_text(data)
            _observe_job_spend(data, candidate_base_url)
            return data
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, RootHttpError):
                status_code = int(getattr(exc, "status_code", 0) or 0)
                error_label = _root_http_error_code(exc) or (
                    f"http_{status_code}" if status_code else type(exc).__name__
                )
            else:
                error_label = type(exc).__name__
            attempts.append({"base_url": candidate_base_url, "error": error_label})
            if index + 1 < len(base_urls) and _should_retry_llm_proxy(exc):
                _LOG.warning("root LLM job poll failed base_url=%s; trying fallback error=%s", candidate_base_url, exc)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return {}


def cancel_response_job(job_id: str, *, base_url: str | None = None, timeout: float = 6) -> Dict[str, Any]:
    """Cancel the queued job at its executing Root. A dispatched job reports a conflict."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,150}", job_id) or job_id in {".", ".."}:
        raise ValueError("A valid inference job ID is required")
    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    home = _normalize_root_base_url(primary.base_url)
    target = _normalize_root_base_url(base_url) if base_url else home
    headers = _identity_headers(ctx, cfg)
    _check_job_origin(primary, target, headers)
    http = _root_http_for_base(primary, home, target, 0)
    return http.request("POST", _inference_route(f"jobs/{job_id}/cancel", headers), json={},
                        headers=headers, timeout=timeout)


@contextmanager
def _response_job_poll_session(
    base_url: str | None,
    *,
    timeout: float,
) -> Iterator[tuple[Any | None, Any | None]]:
    if _legacy_http_enabled() or not _normalize_root_base_url(base_url):
        yield None, None
        return
    ctx = _current_ctx()
    primary, cfg = _root_http_client(ctx)
    primary_base_url = _normalize_root_base_url(getattr(primary, "base_url", None))
    target_base_url = _normalize_root_base_url(base_url)
    _check_job_origin(primary, target_base_url, _identity_headers(ctx, cfg))
    http = _root_http_for_base(primary, primary_base_url, target_base_url, 0)
    session = getattr(http, "session", None)
    if not callable(session):
        yield None, None
        return
    with session(timeout=timeout) as active_http:
        yield active_http, cfg


def _wait_response_job_loop(
    job_id: str,
    *,
    base_url: str | None = None,
    timeout_s: float = 240,
    poll_interval_s: float = 2,
    request_timeout: float | None = None,
    log_interval_s: float = 30,
    progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    on_admission: Callable[[Mapping[str, Any]], None] | None = None,
    cancelled: threading.Event | None = None,
    _poll_http: Any | None = None,
    _poll_cfg: Any | None = None,
) -> Dict[str, Any]:
    started = time.monotonic()
    deadline = started + max(0.1, float(timeout_s))
    interval = max(0.25, float(poll_interval_s))
    log_interval = max(5.0, float(log_interval_s))
    last: Dict[str, Any] = {}
    last_status = ""
    last_poll_error = ""
    next_log_at = started
    poll_count = 0
    poll_error_count = 0
    consecutive_poll_errors = 0
    last_progress_seq = -1
    poll_wall_s = poll_max_s = callback_wall_s = callback_max_s = sleep_wall_s = sleep_max_s = 0.0

    def pause(seconds: float) -> None:
        nonlocal sleep_wall_s, sleep_max_s
        pause_started = time.monotonic()
        if cancelled is None:
            time.sleep(seconds)
        else:
            cancelled.wait(seconds)
        duration = time.monotonic() - pause_started
        sleep_wall_s += duration
        sleep_max_s = max(sleep_max_s, duration)

    def observation(now: float) -> dict[str, Any]:
        progress = last.get("progress") if isinstance(last.get("progress"), Mapping) else {}
        return {
            "schema": "adaos.llm.job_wait_observation.v1",
            "job_id": job_id,
            "root_status": str(last.get("status") or "unknown"),
            "reason": "connection_unavailable" if consecutive_poll_errors else "wait_budget_exhausted",
            "elapsed_ms": round((now - started) * 1000),
            "phase_wall_ms": {
                "poll_total": round(poll_wall_s * 1000), "poll_max": round(poll_max_s * 1000),
                "progress_callback_total": round(callback_wall_s * 1000), "progress_callback_max": round(callback_max_s * 1000),
                "sleep_total": round(sleep_wall_s * 1000), "sleep_max": round(sleep_max_s * 1000),
                "unattributed_loop": round(max(0, now - started - poll_wall_s - callback_wall_s - sleep_wall_s) * 1000),
            },
            "phase_timing_scope": "Disjoint local monotonic wall spans; poll includes HTTP/auth/decode/scheduling, not pure network or model time.",
            "budget_s": float(timeout_s),
            "poll_count": poll_count,
            "poll_error_count": poll_error_count,
            "consecutive_poll_errors": consecutive_poll_errors,
            "last_poll_error": last_poll_error or None,
            "progress": {key: progress[key] for key in (
                "seq", "current_phase", "first_provider_event_at", "last_provider_event_at",
                "provider_event_count", "output_chars",
            ) if key in progress},
            "remote_cancelled": False,
        }
    _LOG.debug(
        "root LLM job wait start job_id=%s base_url=%s timeout_s=%.1f poll_interval_s=%.1f request_timeout_s=%.1f",
        job_id,
        str(base_url or ""),
        float(timeout_s),
        interval,
        float(request_timeout or min(15, interval + 5)),
    )
    while True:
        if cancelled is not None and cancelled.is_set():
            # Only the executing Root can confirm cancellation. A racing
            # dispatch or unavailable Root keeps its original job identity.
            cancel_response_job(job_id, base_url=base_url)
            raise InterruptedError("Queued inference cancelled")
        poll_count += 1
        try:
            poll_started = time.monotonic()
            try:
                last = get_response_job(
                    job_id,
                    base_url=base_url,
                    timeout=request_timeout or min(15, interval + 5),
                    _poll_http=_poll_http,
                    _poll_cfg=_poll_cfg,
                )
            finally:
                poll_duration = time.monotonic() - poll_started
                poll_wall_s += poll_duration
                poll_max_s = max(poll_max_s, poll_duration)
        except Exception as exc:
            if not _retryable_llm_job_poll_error(exc):
                _LOG.warning(
                    "root LLM job wait failed job_id=%s base_url=%s polls=%d elapsed_ms=%.1f error=%s detail=%s",
                    job_id,
                    str(base_url or ""),
                    poll_count,
                    (time.monotonic() - started) * 1000.0,
                    _root_llm_poll_error_label(exc),
                    exc,
                )
                raise
            now = time.monotonic()
            poll_error_count += 1
            consecutive_poll_errors += 1
            last_poll_error = f"{_root_llm_poll_error_label(exc)}: {exc}"
            if now >= deadline:
                raise LlmJobWaitTimeout(observation(now)) from exc
            _LOG.warning(
                "root LLM job poll transient failure job_id=%s base_url=%s polls=%d elapsed_ms=%.1f remaining_ms=%.1f error=%s detail=%s",
                job_id,
                str(base_url or ""),
                poll_count,
                (now - started) * 1000.0,
                max(0.0, (deadline - now) * 1000.0),
                _root_llm_poll_error_label(exc),
                exc,
            )
            pause(min(interval, max(0.0, deadline - now)))
            continue
        now = time.monotonic()
        consecutive_poll_errors = 0
        if on_admission is not None:
            on_admission(last)
        status = str(last.get("status") or "").lower()
        progress = last.get("progress") if isinstance(last.get("progress"), Mapping) else {}
        try:
            progress_seq = int(progress.get("seq") or 0)
        except (TypeError, ValueError):
            progress_seq = 0
        if progress_callback is not None and progress_seq != last_progress_seq:
            callback_started = time.monotonic()
            try:
                progress_callback(dict(progress))
            except Exception:
                _LOG.warning(
                    "root LLM job progress callback failed job_id=%s seq=%s",
                    job_id,
                    progress_seq,
                    exc_info=True,
                )
            finally:
                callback_duration = time.monotonic() - callback_started
                callback_wall_s += callback_duration
                callback_max_s = max(callback_max_s, callback_duration)
            last_progress_seq = progress_seq
        now = time.monotonic()
        if status in {"succeeded", "failed", "cancelled", "canceled"}:
            _LOG.debug(
                "root LLM job wait completed job_id=%s base_url=%s status=%s polls=%d elapsed_ms=%.1f",
                job_id,
                str(base_url or ""),
                status,
                poll_count,
                (now - started) * 1000.0,
            )
            last.setdefault("_client", {})["wait_observation"] = {
                **observation(now), "reason": "terminal_status",
                "remote_cancelled": status in {"cancelled", "canceled"},
            }
            return last
        if status != last_status or now >= next_log_at:
            _LOG.debug(
                "root LLM job wait pending job_id=%s base_url=%s status=%s polls=%d elapsed_ms=%.1f last_poll_error=%s",
                job_id,
                str(base_url or ""),
                status or "unknown",
                poll_count,
                (now - started) * 1000.0,
                last_poll_error,
            )
            next_log_at = now + log_interval
            last_status = status
        if time.monotonic() >= deadline:
            raise LlmJobWaitTimeout(observation(time.monotonic()))
        pause(min(interval, max(0.0, deadline - time.monotonic())))


def wait_response_job(
    job_id: str,
    *,
    base_url: str | None = None,
    timeout_s: float = 240,
    poll_interval_s: float = 2,
    request_timeout: float | None = None,
    log_interval_s: float = 30,
    progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    on_admission: Callable[[Mapping[str, Any]], None] | None = None,
    cancelled: threading.Event | None = None,
) -> Dict[str, Any]:
    wrapper_started = time.monotonic()
    interval = max(0.25, float(poll_interval_s))
    effective_request_timeout = request_timeout or min(15, interval + 5)
    with _response_job_poll_session(
        base_url,
        timeout=effective_request_timeout,
    ) as (poll_http, poll_cfg):
        setup_ms = round((time.monotonic() - wrapper_started) * 1000)
        result = _wait_response_job_loop(
            job_id,
            base_url=base_url,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            request_timeout=request_timeout,
            log_interval_s=log_interval_s,
            progress_callback=progress_callback,
            on_admission=on_admission,
            cancelled=cancelled,
            _poll_http=poll_http,
            _poll_cfg=poll_cfg,
        )
    observed = result.setdefault("_client", {}).setdefault("wait_observation", {})
    observed["session_setup_wall_ms"] = setup_ms
    observed["wrapper_elapsed_ms"] = round((time.monotonic() - wrapper_started) * 1000)
    return result


def _load_prompt(template_path: Path, substitutions: Mapping[str, str]) -> str:
    text = Path(template_path).read_text(encoding="utf-8")
    for key, value in substitutions.items():
        text = text.replace(key, value)
    return text


def request_ts_draft(
    technical_spec: str,
    *,
    model: Optional[str] = None,
    code_map_path: str | Path = "artifacts/code_map.yaml",
    output_path: str | Path | None = None,
    timeout: float | None = None,
) -> Dict[str, Any]:
    """
    Build a TS-focused LLM request and send it via the Root LLM proxy.

    - injects the Technical Specification into the ts_detailed_request template
    - inlines artifacts/code_map.yaml content
    - when output_path is provided, writes the LLM output to that file
      (callers may omit it to keep artifacts in Yjs / memory only)
    """
    code_map_text = Path(code_map_path).read_text(encoding="utf-8") if code_map_path else ""
    prompt_path = Path(__file__).parent / "prompts" / "ts_detailed_request.md"
    prompt = _load_prompt(
        prompt_path,
        {
            "<<<USER_REQUEST>>>": technical_spec.strip(),
            "<<<artifacts\\code_map.yaml>>>": code_map_text.strip(),
        },
    )
    response = send_response(
        [{"role": "user", "content": prompt}],
        model=model,
        timeout=timeout,
    )
    output_text = response.get("output_text") or ""
    final_output_path: str | Path | None = output_path
    if final_output_path:
        out_path = Path(final_output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
    return {
        "request_prompt": prompt,
        "response": response,
        "output_text": output_text,
        "output_path": str(final_output_path) if final_output_path else None,
    }
