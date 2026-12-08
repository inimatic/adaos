from __future__ import annotations


def test_provider_execution_budget_is_root_metadata_not_http_timeout():
    from adaos.sdk.llm.llm_client import _llm_root_payload
    payload, _ = _llm_root_payload([{"role": "user", "content": "test"}], provider_timeout_s=900)
    assert payload["provider_timeout_ms"] == 900000
    assert "timeout" not in payload and "provider_timeout_s" not in payload


def test_provider_budget_rejects_unbounded_values():
    import pytest
    from adaos.sdk.llm.llm_client import _llm_root_payload
    for value in (True, "900", 0, 901, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            _llm_root_payload([], provider_timeout_s=value)

from types import SimpleNamespace

import pytest


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "ADAOS_LLM_ENDPOINT",
        "ADAOS_LLM_MODELS_ENDPOINT",
        "ADAOS_ROOT_LLM_BASE_URL",
        "ADAOS_LLM_ROOT_BASE_URL",
        "ADAOS_ROOT_LLM_FALLBACK_BASE_URLS",
        "ADAOS_ROOT_LLM_PREFER_GLOBAL",
        "ADAOS_ROOT_VERIFY_CA",
        "ADAOS_LLM_ROOT_VERIFY_CA",
        "ADAOS_SUBNET_ID",
        "ADAOS_NODE_ID",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("prefer_global", [False, True])
def test_send_response_uses_root_proxy_with_node_identity(monkeypatch: pytest.MonkeyPatch, tmp_path, prefer_global) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("ADAOS_ROOT_VERIFY_CA", "1")

    ca_path = tmp_path / "ca.cert"
    cert_path = tmp_path / "hub_cert.pem"
    key_path = tmp_path / "hub_private.pem"
    for path in (ca_path, cert_path, key_path):
        path.write_text("test", encoding="utf-8")

    class FakeConfig:
        root_settings = SimpleNamespace(base_url="https://ru.api.inimatic.com")
        subnet_id = "sn_test"
        node_id = "node_test"

        def ca_cert_path(self):
            return ca_path

        def hub_cert_path(self):
            return cert_path

        def hub_key_path(self):
            return key_path

    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="http://127.0.0.1:8777", subnet_id="sn_settings"),
        config=FakeConfig(),
    )
    clients: list[dict[str, object]] = []
    requests: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert
            self.default_headers = dict(default_headers or {})
            clients.append({"base_url": base_url, "verify": verify, "cert": cert})

        def request(self, method, path, **kwargs):
            requests.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            return {"output": [{"content": [{"type": "output_text", "text": "Paris is in France."}]}]}

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.send_response(
        [
            {"role": "system", "content": "Answer facts briefly."},
            {"role": "user", "content": "What is France known for?"},
            {"role": "assistant", "content": "France is known for Paris, culture, and food."},
            {"role": "user", "content": "Where is Paris?"},
        ],
        model="gpt-test",
        max_tokens=40,
        reasoning={"effort": "minimal"},
        request_id="req.test",
        prefer_global=prefer_global,
    )

    assert result["output_text"] == "Paris is in France."
    assert clients[0] == {
        "base_url": "https://ru.api.inimatic.com",
        "verify": str(ca_path),
        "cert": (str(cert_path), str(key_path)),
    }
    assert requests[0]["path"] == "/v1/llm/response"
    expected_base = "https://api.inimatic.com" if prefer_global else "https://ru.api.inimatic.com"
    assert requests[0]["base_url"] == expected_base
    kwargs = requests[0]["kwargs"]  # type: ignore[index]
    assert kwargs["headers"] == {"X-AdaOS-Subnet-Id": "sn_test", "X-AdaOS-Node-Id": "node_test"}
    body = kwargs["json"]  # type: ignore[index]
    assert body["model"] == "gpt-test"
    assert body["request_id"] == "req.test"
    assert body["instructions"] == "Answer facts briefly."
    assert body["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "What is France known for?"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "France is known for Paris, culture, and food."}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "Where is Paris?"}]},
    ]
    assert body["max_output_tokens"] == 40
    assert body["reasoning"] == {"effort": "minimal"}
    assert "max_tokens" not in body
    assert result["_protocol"]["llm_proxy"] == {
        "base_url": expected_base,
        "fallback": False,
        "attempts": [],
    }


def test_list_llm_models_passes_development_scope_as_query_params(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    requests: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url

        def request(self, method, path, **kwargs):
            requests.append({"method": method, "path": path, "kwargs": kwargs})
            return {"data": [], "model_profiles": []}

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    llm.list_llm_models(scope="development")

    assert requests[0]["path"] == "/v1/llm/models"
    assert requests[0]["kwargs"]["params"] == {"scope": "development"}  # type: ignore[index]


def test_report_codex_usage_uses_hub_economic_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com", subnet_id="sn_settings"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    requests: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            requests.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            return {"ok": True, "duplicate": False, "event": {"event_id": "codex_usage_1"}}

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.report_codex_usage(
        {
            "idempotency_key": "builder:req-1:codex_usage",
            "total_tokens": 123,
            "accuracy": "reported",
        },
        root_base_url="https://api.inimatic.com",
        timeout=3,
    )

    assert result["ok"] is True
    assert requests[0]["base_url"] == "https://api.inimatic.com"
    assert requests[0]["method"] == "POST"
    assert requests[0]["path"] == "/v1/hub/economic/codex/usage"
    kwargs = requests[0]["kwargs"]  # type: ignore[index]
    assert kwargs["timeout"] == 3
    assert kwargs["headers"] == {"X-AdaOS-Subnet-Id": "sn_test", "X-AdaOS-Node-Id": "node_test"}
    assert kwargs["json"]["schema"] == "adaos.root_mgmnt.codex_usage_event.v1"  # type: ignore[index]


def test_llm_root_payload_uses_profile_scope_without_forcing_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    monkeypatch.delenv("ADAOS_LLM_MODEL", raising=False)

    payload, _messages = llm._llm_root_payload(
        [{"role": "user", "content": "Build the interface."}],
        profile_scope="development",
    )

    assert "model" not in payload
    assert payload["profile_scope"] == "development"


def test_send_response_falls_back_when_zone_proxy_cannot_reach_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://ru.api.inimatic.com":
                raise llm.RootHttpError(
                    "unsupported country",
                    status_code=403,
                    payload={"error": {"code": "unsupported_country_region_territory"}},
                )
            return {"output": [{"content": [{"type": "output_text", "text": "fallback ok"}]}]}

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.send_response([{"role": "user", "content": "Return ok."}])

    assert [call["base_url"] for call in calls] == ["https://ru.api.inimatic.com", "https://api.inimatic.com"]
    assert result["output_text"] == "fallback ok"
    assert result["_protocol"]["llm_proxy"] == {
        "base_url": "https://api.inimatic.com",
        "fallback": True,
        "attempts": [{"base_url": "https://ru.api.inimatic.com", "error": "unsupported_country_region_territory"}],
    }


def test_send_response_falls_back_when_zone_proxy_upstream_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[str] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append(self.base_url)
            if self.base_url == "https://ru.api.inimatic.com":
                raise llm.RootHttpError(
                    "llm_proxy_upstream_failed",
                    status_code=503,
                    error_code="llm_proxy_upstream_failed",
                    payload={"ok": False, "error": "llm_proxy_upstream_failed"},
                )
            return {"output": [{"content": [{"type": "output_text", "text": "global root ok"}]}]}

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.send_response([{"role": "user", "content": "Return ok."}])

    assert calls == ["https://ru.api.inimatic.com", "https://api.inimatic.com"]
    assert result["output_text"] == "global root ok"
    assert result["_protocol"]["llm_proxy"] == {
        "base_url": "https://api.inimatic.com",
        "fallback": True,
        "attempts": [{"base_url": "https://ru.api.inimatic.com", "error": "llm_proxy_upstream_failed"}],
    }


def test_send_response_does_not_fallback_on_root_policy_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("ADAOS_ROOT_LLM_FALLBACK_BASE_URLS", "https://ru.api.inimatic.com")
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[str] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append(self.base_url)
            raise llm.RootHttpError(
                "subnet_not_allowed",
                status_code=403,
                error_code="subnet_not_allowed",
                payload={"ok": False, "error": "subnet_not_allowed"},
            )

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    with pytest.raises(llm.RootHttpError):
        llm.send_response([{"role": "user", "content": "Return ok."}])

    assert calls == ["https://api.inimatic.com"]


def test_response_jobs_submit_and_poll_same_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    monkeypatch.setenv("ADAOS_ROOT_LLM_PREFER_GLOBAL", "0")
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if method == "GET" and path == "/v1/health":
                return {"ok": True}
            if method == "POST" and path == "/v1/llm/jobs":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_test",
                    "request_id": "req.async",
                    "status": "queued",
                }
            if method == "GET" and path == "/v1/llm/jobs/llm_job_test":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_test",
                    "request_id": "req.async",
                    "status": "succeeded",
                    "response": {"output": [{"content": [{"type": "output_text", "text": "async ok"}]}]},
                }
            raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=3,
    )
    assert submitted["job_id"] == "llm_job_test"
    assert submitted["_client"]["base_url"] == "https://ru.api.inimatic.com"
    assert submitted["_protocol"]["llm_proxy"]["base_url"] == "https://ru.api.inimatic.com"

    polled = llm.get_response_job("llm_job_test", base_url=submitted["_client"]["base_url"])
    assert polled["status"] == "succeeded"
    assert polled["output_text"] == "async ok"
    assert [call["path"] for call in calls] == ["/v1/health", "/v1/llm/jobs", "/v1/llm/jobs/llm_job_test"]


def test_response_job_submit_prefers_global_root_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_global",
                    "request_id": "req.async",
                    "status": "queued",
                }
            if self.base_url == "https://ru.api.inimatic.com":
                raise AssertionError("regional root should only be a fallback when global submit succeeds")
            raise AssertionError(f"unexpected request {self.base_url} {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=15,
    )

    assert submitted["job_id"] == "llm_job_global"
    assert submitted["_client"]["base_url"] == "https://api.inimatic.com"
    assert [f"{call['base_url']} {call['method']} {call['path']}" for call in calls] == [
        "https://api.inimatic.com POST /v1/llm/jobs",
    ]


@pytest.mark.parametrize(("regional_status", "missing_route"), [(421, False), (404, False), (404, True)])
def test_viewer_submit_never_downgrades_and_reuses_the_executing_root(monkeypatch, regional_status, missing_route):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.sdk.llm import llm_client as llm
    from adaos.services.ai.queue_visibility import viewer_tag
    from adaos.services.policy.caller import verified_caller

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("ADAOS_ROOT_LLM_PREFER_GLOBAL", "0")
    monkeypatch.setenv("ADAOS_ROOT_LLM_HEALTHCHECK_PRIMARY", "0")
    monkeypatch.setattr(llm, "_ROOT_LLM_HEALTH_CACHE", {})
    regional, executing = "https://ru.api.inimatic.com", "https://api.inimatic.com"
    monkeypatch.setattr(llm, "_current_ctx", lambda: SimpleNamespace(
        settings=SimpleNamespace(api_base=regional), config=SimpleNamespace(subnet_id="alpha")))
    calls = []

    class Transport:
        def __init__(self, base_url, **options):
            self.base_url = base_url

        def request(self, method, path, *, headers, **options):
            calls.append((self.base_url, method, path, headers["X-AdaOS-Inference-Viewer"]))
            if self.base_url == regional:
                if missing_route:
                    body = "<html><body><pre>Cannot POST /v1/hub/llm/jobs</pre></body></html>"
                    raise llm.RootHttpError(body, status_code=404, payload=body)
                code = "llm_viewer_executing_root_required" if regional_status == 421 else "not_found"
                raise llm.RootHttpError(code, status_code=regional_status, error_code=code)
            return {"job_id": "job:1", "request_id": "turn", "status": "queued"}

    monkeypatch.setattr(llm, "RootHttpClient", Transport)
    with verified_caller(SubjectRef("user", "alice")):
        viewer = viewer_tag("alpha")
        if regional_status == 404:
            with pytest.raises(llm.RootHttpError) as outcome:
                llm.submit_response_job([], request_id="turn")
            assert outcome.value.status_code == 404
            assert outcome.value.error_code == ("llm_viewer_route_unavailable" if missing_route else "not_found")
            assert calls == [(regional, "POST", "/v1/hub/llm/jobs", viewer)]
            return
        job = llm.submit_response_job([], request_id="turn")
        assert job["_client"]["base_url"] == executing
        llm.get_response_job(job["job_id"], base_url=executing)
        llm.cancel_response_job(job["job_id"], base_url=executing)
        for read in [llm.get_response_job, llm.cancel_response_job]:
            with pytest.raises(llm.RootHttpError, match="configured routes"):
                read("job:1", base_url="https://unconfigured.invalid")
    assert calls == [
        (regional, "POST", "/v1/hub/llm/jobs", viewer),
        (executing, "POST", "/v1/hub/llm/jobs", viewer),
        (executing, "GET", "/v1/hub/llm/jobs/job:1", viewer),
        (executing, "POST", "/v1/hub/llm/jobs/job:1/cancel", viewer),
    ]


@pytest.mark.parametrize("endpoint,jobs,allowed", [
    ("https://custom.invalid/v1/llm/response", None, True),
    ("https://custom.invalid/v1/llm/response", "https://custom.invalid/v1/llm/jobs", True),
    ("https://custom.invalid/v1/hub/llm/response", "https://CUSTOM.invalid:443/v1/hub/llm/jobs", True),
    ("http://[::1]:8777/v1/llm/response", None, True),
    ("http://custom.invalid/v1/llm/response", None, False),
    ("https://custom.invalid/something-else", None, False),
    ("https://custom.invalid/v1/llm/response", "https://other.invalid/v1/llm/jobs", False),
])
def test_private_legacy_origin_retains_the_original_funding_destination(monkeypatch, endpoint, jobs, allowed):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.sdk.llm import llm_client as llm
    from adaos.services.policy.caller import verified_caller

    monkeypatch.setenv("ADAOS_LLM_ENDPOINT", endpoint)
    monkeypatch.delenv("ADAOS_LLM_JOBS_ENDPOINT", raising=False)
    if jobs:
        monkeypatch.setenv("ADAOS_LLM_JOBS_ENDPOINT", jobs)
    assert llm._legacy_http_enabled()
    with verified_caller(SubjectRef("user", "alice")):
        if allowed:
            assert not llm._legacy_http_enabled()
            assert llm._root_llm_base_urls(SimpleNamespace(base_url="https://default.invalid")) == [
                endpoint.partition("/v1/")[0]
            ]
        else:
            with pytest.raises(llm.RootHttpError) as outcome:
                llm._legacy_http_enabled()
            assert outcome.value.error_code == "llm_viewer_executing_root_required"


def test_response_job_submit_does_not_healthcheck_preferred_global_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://api.inimatic.com" and method == "GET" and path == "/v1/health":
                raise AssertionError("preferred global root submit must not be gated by health preflight")
            if self.base_url == "https://api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_global",
                    "request_id": "req.async",
                    "status": "queued",
                }
            if self.base_url == "https://ru.api.inimatic.com":
                raise AssertionError("regional root should only be a fallback when global submit fails")
            raise AssertionError(f"unexpected request {self.base_url} {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=15,
    )

    assert submitted["job_id"] == "llm_job_global"
    assert [f"{call['base_url']} {call['method']} {call['path']}" for call in calls] == [
        "https://api.inimatic.com POST /v1/llm/jobs",
    ]


@pytest.mark.parametrize('pinned', [False, True])
def test_response_job_submit_recovers_primary_job_after_timeout(monkeypatch: pytest.MonkeyPatch, pinned: bool) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    monkeypatch.setenv("ADAOS_ROOT_LLM_PREFER_GLOBAL", "0")
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://ru.api.inimatic.com" and method == "GET" and path == "/v1/health":
                return {"ok": True}
            if self.base_url == "https://ru.api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                raise llm.RootHttpError(
                    "POST /v1/llm/jobs failed: The read operation timed out",
                    status_code=0,
                )
            if self.base_url == "https://ru.api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs/lookup":
                assert kwargs["json"]["request_id"] == "req.async"
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_recovered",
                    "request_id": "req.async",
                    "status": "queued",
                }
            if self.base_url == "https://api.inimatic.com":
                raise AssertionError("submit recovery must avoid global fallback when primary owns the job")
            raise AssertionError(f"unexpected request {self.base_url} {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    if pinned:
        monkeypatch.setattr(llm, '_root_llm_base_urls', lambda *_args, **_kwargs: ['https://ru.api.inimatic.com'])

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=3,
    )

    assert submitted["job_id"] == "llm_job_recovered"
    assert submitted["_client"]["base_url"] == "https://ru.api.inimatic.com"
    assert submitted["_client"]["recovered_after_submit_error"] is True
    assert [f"{call['base_url']} {call['method']} {call['path']}" for call in calls] == ([] if pinned else ["https://ru.api.inimatic.com GET /v1/health"]) + [
        "https://ru.api.inimatic.com POST /v1/llm/jobs",
        "https://ru.api.inimatic.com POST /v1/llm/jobs/lookup",
    ]


def test_wait_response_job_retries_transient_poll_502(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if method == "GET" and path == "/v1/llm/jobs/llm_job_retry":
                attempt = sum(1 for call in calls if call["path"] == path)
                if attempt == 1:
                    return {
                        "ok": True,
                        "schema": "adaos.root.llm.job.v1",
                        "job_id": "llm_job_retry",
                        "status": "queued",
                    }
                if attempt == 2:
                    raise llm.RootHttpError(
                        "<html><body><h1>502 Bad Gateway</h1></body></html>",
                        status_code=502,
                        payload="<html><body><h1>502 Bad Gateway</h1></body></html>",
                    )
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_retry",
                    "status": "succeeded",
                    "response": {"output": [{"content": [{"type": "output_text", "text": "done"}]}]},
                }
            raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.wait_response_job(
        "llm_job_retry",
        base_url="https://api.inimatic.com",
        timeout_s=2,
        poll_interval_s=0.01,
        request_timeout=0.25,
    )

    assert result["status"] == "succeeded"
    assert result["output_text"] == "done"
    assert [call["path"] for call in calls] == [
        "/v1/llm/jobs/llm_job_retry",
        "/v1/llm/jobs/llm_job_retry",
        "/v1/llm/jobs/llm_job_retry",
    ]


def test_wait_response_job_reuses_one_root_http_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    lifecycle = {"created": 0, "entered": 0, "exited": 0}
    statuses = iter(("running", "succeeded"))

    class _Session:
        def __init__(self, client):
            self.client = client

        def __enter__(self):
            lifecycle["entered"] += 1
            return self.client

        def __exit__(self, exc_type, exc, tb):  # noqa: ARG002
            lifecycle["exited"] += 1
            return False

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):  # noqa: ARG002
            lifecycle["created"] += 1
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def session(self, *, timeout=None):  # noqa: ARG002
            return _Session(self)

        def request(self, method, path, **kwargs):  # noqa: ARG002
            assert method == "GET"
            assert path == "/v1/llm/jobs/llm_job_session"
            return {
                "ok": True,
                "schema": "adaos.root.llm.job.v1",
                "job_id": "llm_job_session",
                "status": next(statuses),
            }

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    result = llm.wait_response_job(
        "llm_job_session",
        base_url="https://api.inimatic.com",
        timeout_s=2,
        poll_interval_s=0.01,
        request_timeout=0.25,
    )

    assert result["status"] == "succeeded"
    assert lifecycle == {"created": 1, "entered": 1, "exited": 1}


def test_llm_root_payload_includes_stream_prompt_cache_and_text_format_controls() -> None:
    from adaos.sdk.llm import llm_client as llm

    payload, _messages = llm._llm_root_payload(
        [{"role": "system", "content": "Stable contract"}, {"role": "user", "content": "Change UI"}],
        model="gpt-5",
        stream=True,
        prompt_cache_key="adaos-builder-cache",
        prompt_cache_retention="24h",
        stream_protocol="jsonl",
        patch_stream={
            "receiver": "builder.prototype.patch_stream",
            "webspace_id": "preview-ws",
        },
        text={"format": {"type": "json_object"}},
        tools=[{"type": "web_search"}],
        tool_choice="auto",
        max_tool_calls=4,
        parallel_tool_calls=False,
    )

    assert payload["stream"] is True
    assert payload["prompt_cache_key"] == "adaos-builder-cache"
    assert payload["prompt_cache_retention"] == "24h"
    assert payload["stream_protocol"] == "jsonl"
    assert payload["patch_stream"] == {
        "receiver": "builder.prototype.patch_stream",
        "webspace_id": "preview-ws",
    }
    assert payload["text"] == {"format": {"type": "json_object"}}
    assert payload["tools"] == [{"type": "web_search"}]
    assert payload["tool_choice"] == "auto"
    assert payload["max_tool_calls"] == 4
    assert payload["parallel_tool_calls"] is False
    assert payload["instructions"] == "Stable contract"


def test_wait_response_job_reports_each_progress_sequence_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    jobs = iter(
        [
            {"status": "running", "progress": {"seq": 1, "current_phase": "provider"}},
            {"status": "running", "progress": {"seq": 1, "current_phase": "provider"}},
            {"status": "running", "progress": {"seq": 2, "current_phase": "generating"}},
            {"status": "succeeded", "progress": {"seq": 3, "current_phase": "completed"}},
        ]
    )
    monkeypatch.setattr(llm, "get_response_job", lambda *args, **kwargs: next(jobs))
    progress: list[dict[str, object]] = []

    result = llm.wait_response_job(
        "llm_job_progress",
        timeout_s=2,
        poll_interval_s=0.01,
        progress_callback=lambda value: progress.append(dict(value)),
    )

    assert result["status"] == "succeeded"
    assert [item["seq"] for item in progress] == [1, 2, 3]


@pytest.mark.parametrize("disconnect", [False, True])
def test_wait_budget_preserves_remote_progress_and_distinguishes_transport(monkeypatch, disconnect):
    from adaos.sdk.llm import llm_client as llm

    clock = [0.0]
    calls = []
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def poll(job_id, **kwargs):
        calls.append((job_id, kwargs))
        if disconnect and len(calls) > 1:
            raise llm.RootHttpError("Temporary gateway failure", status_code=502)
        return {"status": "running", "progress": {
            "seq": 7, "current_phase": "generating", "output_chars": 1200,
            "last_provider_event_at": "2026-09-14T18:25:00Z",
        }}

    monkeypatch.setattr(llm, "get_response_job", poll)
    with pytest.raises(llm.LlmJobWaitTimeout) as caught:
        llm._wait_response_job_loop("slow-job", timeout_s=3, poll_interval_s=1, request_timeout=0.25)
    observed = caught.value.observation
    assert observed["root_status"] == "running"
    assert observed["remote_cancelled"] is False
    assert observed["elapsed_ms"] == 3000
    assert observed["progress"]["output_chars"] == 1200
    assert observed["poll_count"] == 4
    assert observed["poll_error_count"] == (3 if disconnect else 0)
    assert observed["reason"] == ("connection_unavailable" if disconnect else "wait_budget_exhausted")
    assert all(options["timeout"] == 0.25 for _, options in calls)


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled", "canceled"])
def test_wait_observes_terminal_status_without_polling_again(monkeypatch, status):
    from adaos.sdk.llm import llm_client as llm

    monkeypatch.setattr(llm, "get_response_job", lambda *a, **kw: {"status": status})
    result = llm._wait_response_job_loop("terminal-job", timeout_s=0.01)
    assert result["status"] == status
    assert result["_client"]["wait_observation"]["reason"] == "terminal_status"
    assert result["_client"]["wait_observation"]["poll_count"] == 1


def test_response_job_submit_skips_unhealthy_primary_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    monkeypatch.setenv("ADAOS_ROOT_LLM_PREFER_GLOBAL", "0")
    monkeypatch.setenv("ADAOS_ROOT_LLM_HEALTHCHECK_TIMEOUT_S", "0.25")
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url
            self.verify = verify
            self.cert = cert

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://ru.api.inimatic.com" and method == "GET" and path == "/v1/health":
                raise llm.RootHttpError(
                    "GET /v1/health failed: _ssl.c:989: The handshake operation timed out",
                    status_code=0,
                )
            if self.base_url == "https://ru.api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                raise AssertionError("unhealthy primary root must not receive llm job POST")
            if self.base_url == "https://api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_global",
                    "request_id": "req.async",
                    "status": "queued",
                }
            raise AssertionError(f"unexpected request {self.base_url} {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=15,
    )

    assert submitted["job_id"] == "llm_job_global"
    assert submitted["_client"]["base_url"] == "https://api.inimatic.com"
    assert [f"{call['base_url']} {call['method']} {call['path']}" for call in calls] == [
        "https://ru.api.inimatic.com GET /v1/health",
        "https://api.inimatic.com POST /v1/llm/jobs",
    ]
    assert submitted["_protocol"]["llm_proxy"] == {
        "base_url": "https://api.inimatic.com",
        "fallback": True,
        "attempts": [
            {
                "base_url": "https://ru.api.inimatic.com",
                "error": "root_health_unavailable",
                "detail": "RootHttpError: GET /v1/health failed: _ssl.c:989: The handshake operation timed out",
            }
        ],
    }


def test_response_job_submit_uses_short_default_health_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.sdk.llm import llm_client as llm

    _clear_llm_env(monkeypatch)
    llm._ROOT_LLM_HEALTH_CACHE.clear()
    monkeypatch.setenv("ADAOS_ROOT_LLM_PREFER_GLOBAL", "0")
    fake_ctx = SimpleNamespace(
        settings=SimpleNamespace(api_base="https://ru.api.inimatic.com"),
        config=SimpleNamespace(subnet_id="sn_test", node_id="node_test"),
    )
    calls: list[dict[str, object]] = []

    class FakeRootHttpClient:
        def __init__(self, base_url, verify=True, cert=None, default_headers=None):
            self.base_url = base_url

        def request(self, method, path, **kwargs):
            calls.append({"base_url": self.base_url, "method": method, "path": path, "kwargs": kwargs})
            if self.base_url == "https://ru.api.inimatic.com" and method == "GET" and path == "/v1/health":
                raise llm.RootHttpError("GET /v1/health failed: timed out", status_code=0)
            if self.base_url == "https://api.inimatic.com" and method == "POST" and path == "/v1/llm/jobs":
                return {
                    "ok": True,
                    "schema": "adaos.root.llm.job.v1",
                    "job_id": "llm_job_global",
                    "request_id": "req.async",
                    "status": "queued",
                }
            raise AssertionError(f"unexpected request {self.base_url} {method} {path}")

    monkeypatch.setattr(llm, "_current_ctx", lambda: fake_ctx)
    monkeypatch.setattr(llm, "RootHttpClient", FakeRootHttpClient)

    submitted = llm.submit_response_job(
        [{"role": "user", "content": "Return ok."}],
        request_id="req.async",
        timeout=15,
    )

    assert submitted["job_id"] == "llm_job_global"
    assert calls[0]["kwargs"]["timeout"] == 1.0
def test_provider_retry_cap_is_validated_as_transport_metadata():
    from adaos.sdk.llm.llm_client import _llm_root_payload
    payload, _ = _llm_root_payload([{"role": "user", "content": "Test"}], provider_max_attempts=1)
    assert payload["provider_max_attempts"] == 1
    for value in (True, "1", 0, 5, 1.5):
        with pytest.raises(ValueError, match="provider_max_attempts"):
            _llm_root_payload([], provider_max_attempts=value)
def test_durable_cancellation_addresses_only_the_accepted_job(monkeypatch):
    import threading
    from adaos.sdk.llm import llm_client as client
    from adaos.services.root.client import RootHttpError
    stop = threading.Event()
    calls = []

    def submit(*args, **kwargs):
        calls.append("submit")
        stop.set()
        return {"job_id": "job.one", "status": "queued", "_client": {"base_url": "https://root.test"}}

    monkeypatch.setattr(client, "submit_response_job", submit)
    monkeypatch.setattr(client, "_legacy_http_enabled", lambda: True)
    monkeypatch.setattr(client, "cancel_response_job", lambda job_id, **kwargs: calls.append((job_id, kwargs["base_url"])))
    with pytest.raises(InterruptedError, match="cancelled"):
        client.send_response([], durable=True, cancelled=stop)
    assert calls == ["submit", ("job.one", "https://root.test")]
    with pytest.raises(InterruptedError, match="before submission"):
        client.send_response([], durable=True, cancelled=stop)
    monkeypatch.setattr(client, "submit_response_job", lambda *a, **k: {
        "job_id": "job.failed", "status": "failed", "error": {"error": "llm_upstream_error", "status": 503}})
    with pytest.raises(RootHttpError) as failed:
        client.send_response([], durable=True)
    assert failed.value.status_code == 503

def test_conversation_observation_timeout_resumes_the_same_job_without_repaying(monkeypatch):
    from adaos.sdk.llm import llm_client as llm

    submits, polls = [], []
    def submit(*args, **kwargs):
        submits.append(kwargs['request_id'])
        return {'job_id': 'paid-job', 'status': 'queued', '_client': {'base_url': 'https://root.test'}}
    def wait(job_id, **kwargs):
        polls.append((job_id, kwargs['base_url'], kwargs['timeout_s']))
        if len(polls) == 1:
            raise llm.LlmJobWaitTimeout(dict(job_id=job_id, root_status='queued', reason='wait_budget_exhausted',
                                                elapsed_ms=60000, last_poll_error=None))
        return {'job_id': job_id, 'status': 'succeeded', 'output_text': 'ready'}
    monkeypatch.setattr(llm,'submit_response_job',submit)
    monkeypatch.setattr(llm,'wait_response_job',wait)
    result = llm.send_response([], durable=True, request_id='original', timeout=60, on_admission=lambda _: None)
    assert submits == ['original']
    assert polls == [('paid-job','https://root.test',60)] * 2
    assert result['output_text'] == 'ready'
