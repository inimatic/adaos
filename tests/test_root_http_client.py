from __future__ import annotations

import ssl

import pytest

from adaos.services.root import client as root_client_module
from adaos.services.root.client import RootHttpClient, RootHttpError


class _FakeRootHttpLogger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def debug(self, *args) -> None:
        self.calls.append(("debug", args))

    def info(self, *args) -> None:
        self.calls.append(("info", args))

    def warning(self, *args, **kwargs) -> None:  # noqa: ARG002
        self.calls.append(("warning", args))


def test_effective_verify_reuses_default_ssl_context(monkeypatch) -> None:
    root_client_module._SSL_CONTEXT_CACHE.clear()
    calls = {"count": 0}
    real_create_default_context = ssl.create_default_context

    def create_default_context(*args, **kwargs):
        calls["count"] += 1
        return real_create_default_context(*args, **kwargs)

    monkeypatch.setattr(root_client_module.ssl, "create_default_context", create_default_context)

    first = RootHttpClient._effective_verify(True)
    second = RootHttpClient._effective_verify(True)

    assert isinstance(first, ssl.SSLContext)
    assert second is first
    assert calls["count"] == 1


def test_scoped_session_reuses_one_httpx_client(monkeypatch) -> None:
    lifecycle = {"created": 0, "entered": 0, "exited": 0, "requests": 0}

    class _Response:
        status_code = 200
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            lifecycle["created"] += 1

        def __enter__(self):
            lifecycle["entered"] += 1
            return self

        def __exit__(self, exc_type, exc, tb):  # noqa: ARG002
            lifecycle["exited"] += 1
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            lifecycle["requests"] += 1
            return _Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)
    client = RootHttpClient(base_url="https://api.example.test")

    with client.session(timeout=3) as session:
        assert session.request("GET", "/v1/one") == {"ok": True}
        assert session.request("GET", "/v1/two") == {"ok": True}

    assert lifecycle == {"created": 1, "entered": 1, "exited": 1, "requests": 2}


def test_ssl_context_cache_isolates_client_credentials_and_rotation(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ssl.SSLContext, 'load_cert_chain', lambda *a,**kw:None)
    root_client_module._SSL_CONTEXT_CACHE.clear()
    certificate = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    certificate.write_text("fixture certificate", encoding="utf-8")
    key.write_text("fixture key", encoding="utf-8")
    credential = (str(certificate), str(key))
    public = RootHttpClient._effective_verify(True)
    private = RootHttpClient._effective_verify(True, cert=credential)
    assert private is not public
    assert RootHttpClient._effective_verify(True, cert=credential) is private
    assert RootHttpClient._effective_verify(True) is public
    key.write_text("rotated fixture key, different material", encoding="utf-8")
    rotated = RootHttpClient._effective_verify(True, cert=credential)
    assert rotated is not private
    assert rotated is not public


def test_hosted_registry_resolution_uses_the_hub_identity_with_either_ca_mode(tmp_path, monkeypatch) -> None:
    import json
    from datetime import datetime, timedelta, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from ipaddress import ip_address
    from threading import Thread
    from types import SimpleNamespace

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Hosted Root test CA")])
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def certificate(name, public_key):
        return (x509.CertificateBuilder().subject_name(name).issuer_name(ca_name)
                .public_key(public_key).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1)))

    ca_cert = certificate(ca_name, ca_key.public_key()).add_extension(
        x509.BasicConstraints(ca=True, path_length=0), critical=True,
    ).sign(ca_key, hashes.SHA256())
    ca_path = tmp_path / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    def identity(name, *, server=False):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = certificate(subject, key.public_key())
        if server:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
        cert_path = tmp_path / f"{name}.pem"
        key_path = tmp_path / f"{name}.key"
        cert_path.write_bytes(builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        return cert_path, key_path

    hub_cert, hub_key = identity("hub-publisher")
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(*identity("root", server=True))
    server_tls.load_verify_locations(cafile=ca_path)
    server_tls.verify_mode = ssl.CERT_REQUIRED
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            subject = dict(part[0] for part in self.connection.getpeercert()["subject"])
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            observed.append((self.path, subject["commonName"], request, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"lease":"verified-fixture"}')

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"https://127.0.0.1:{server.server_port}"
            config = SimpleNamespace(root_settings=SimpleNamespace(base_url=base_url),
                                     hub_cert_path=lambda: hub_cert, hub_key_path=lambda: hub_key,
                                     ca_cert_path=lambda: ca_path)
            client = RootHttpClient.from_hub_config(config)
            assert client is not None
            for mode in ("append", "replace"):
                monkeypatch.setenv("ADAOS_ROOT_CA_MODE", mode)
                assert client.resolve_mcp_registry_read("a" * 43) == {"lease": "verified-fixture"}
                with pytest.raises(RootHttpError):
                    RootHttpClient(base_url, verify=str(ca_path)).resolve_mcp_registry_read("a" * 43)
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert observed == [("/v1/hub/mcp/registry-read/resolve", "hub-publisher", {"ticket": "a" * 43}, None)] * 2


@pytest.mark.parametrize("pooled", [False, True])
def test_mtls_httpx_mutation_does_not_authenticate_certificate_free_clients(monkeypatch, tmp_path, pooled) -> None:
    root_client_module._SSL_CONTEXT_CACHE.clear()
    certificate = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    certificate.write_text("fixture certificate", encoding="utf-8")
    key.write_text("fixture key", encoding="utf-8")
    identity_by_context = {}
    seen = []
    monkeypatch.setattr(ssl.SSLContext, 'load_cert_chain',
        lambda ctx,certificate,key:identity_by_context.__setitem__(id(ctx),(certificate,key)))

    class Response:
        status_code = 200
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class Client:
        def __init__(self, *, verify, cert, **kwargs):
            if cert:
                # HTTPX's create_ssl_context calls load_cert_chain on verify.
                identity_by_context[id(verify)] = cert
            seen.append(identity_by_context.get(id(verify)))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", Client)
    credential = (str(certificate), str(key))
    for cert in (None, credential, None):
        http = RootHttpClient(base_url="https://api.example.test", cert=cert)
        if pooled:
            with http.session() as session:
                assert session.request("GET", "/probe") == {"ok": True}
        else:
            assert http.request("GET", "/probe") == {"ok": True}
    assert seen == [None, credential, None]


@pytest.mark.parametrize('pooled', [False, True])
def test_concurrent_root_clients_never_reconfigure_an_active_tls_context(monkeypatch, tmp_path, pooled):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    root_client_module._SSL_CONTEXT_CACHE.clear()
    paths=(tmp_path/'client.pem',tmp_path/'client.key')
    for path in paths:path.write_text('fixture')
    configured=[]
    monkeypatch.setattr(ssl.SSLContext,'load_cert_chain',lambda ctx,*args:configured.append(id(ctx)))
    barrier=threading.Barrier(8)
    class Response:
        status_code=200;content=b'{}';text='{}'
        def json(self):return {}
    class Client:
        def __init__(self,*,verify,cert,**kwargs):
            assert id(verify) in configured
            # Passing cert here makes HTTPX mutate the shared SSLContext.
            assert cert is None
            self.verify=verify
            barrier.wait(timeout=10)
        def __enter__(self):return self
        def __exit__(self,*args):return False
        def request(self,*args,**kwargs):return Response()
    monkeypatch.setattr(root_client_module.httpx,'Client',Client)
    http=RootHttpClient(base_url='https://root.invalid',cert=tuple(map(str,paths)))
    def read(_):
        if pooled:
            with http.session() as client:return client.request('GET','/health')
        return http.request('GET','/health')
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(read,range(8))) == [{}]*8
    assert len(configured) == 1


def test_routine_control_report_success_is_aggregated(monkeypatch) -> None:
    class _Response:
        status_code = 202
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)
    fake_logger = _FakeRootHttpLogger()
    monkeypatch.setattr(root_client_module, "_ROOT_HTTP_LOG", fake_logger)
    monotonic = {"now": 100.0}
    monkeypatch.setattr(root_client_module.time, "monotonic", lambda: monotonic["now"])
    root_client_module._ROUTINE_ROOT_HTTP_LOG_WINDOWS.clear()
    client = RootHttpClient(base_url="https://api.example.test")

    assert client.request("POST", "/v1/hub/control/report") == {"ok": True}
    assert client.request("POST", "/v1/hub/control/report") == {"ok": True}

    assert fake_logger.calls == []

    monotonic["now"] += 300.0
    assert client.request("POST", "/v1/hub/control/report") == {"ok": True}

    assert fake_logger.calls
    assert fake_logger.calls[-1][0] == "debug"
    assert fake_logger.calls[-1][1][0].startswith("root http routine summary")
    assert fake_logger.calls[-1][1][4] == 3


def test_slow_routine_control_report_success_remains_visible(monkeypatch) -> None:
    class _Response:
        status_code = 202
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    perf_counter = iter((10.0, 11.25))
    monkeypatch.setattr(root_client_module.time, "perf_counter", lambda: next(perf_counter))
    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)
    fake_logger = _FakeRootHttpLogger()
    monkeypatch.setattr(root_client_module, "_ROOT_HTTP_LOG", fake_logger)
    root_client_module._ROUTINE_ROOT_HTTP_LOG_WINDOWS.clear()

    assert RootHttpClient(base_url="https://api.example.test").request(
        "POST",
        "/v1/hub/control/report",
    ) == {"ok": True}

    assert fake_logger.calls[-1][0] == "warning"
    assert fake_logger.calls[-1][1][0].startswith("root http slow response")


def test_non_report_control_success_keeps_info(monkeypatch) -> None:
    class _Response:
        status_code = 202
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)
    fake_logger = _FakeRootHttpLogger()
    monkeypatch.setattr(root_client_module, "_ROOT_HTTP_LOG", fake_logger)
    client = RootHttpClient(base_url="https://api.example.test")

    assert client.request("POST", "/v1/hub/control/other") == {"ok": True}

    assert fake_logger.calls
    assert fake_logger.calls[-1][0] == "info"


def test_binary_response_preserves_bytes_without_text_decoding(monkeypatch) -> None:
    archive = b"PK\x03\x04\xff\x00artifact"

    class _Response:
        status_code = 200
        content = archive
        text = "must not be used"

        def json(self):
            raise AssertionError("binary success must not be decoded as JSON")

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)

    assert RootHttpClient(base_url="https://api.example.test").request(
        "GET",
        "/v1/artifacts/packages/digest/content",
        response_bytes=True,
    ) == archive


def test_binary_response_keeps_structured_error_contract(monkeypatch) -> None:
    class _Response:
        status_code = 404
        content = b'{"error":"package_not_found"}'
        text = '{"error":"package_not_found"}'

        def json(self):
            return {"error": "package_not_found"}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)

    with pytest.raises(RootHttpError) as raised:
        RootHttpClient(base_url="https://api.example.test").request(
            "GET",
            "/v1/artifacts/packages/digest/content",
            response_bytes=True,
        )

    assert raised.value.status_code == 404
    assert raised.value.error_code == "package_not_found"


def test_hub_control_report_uses_short_configurable_timeout(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _Response:
        status_code = 202
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *args, **kwargs):
            captured["timeout"] = kwargs.get("timeout")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def request(self, *args, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setenv("ADAOS_HUB_CONTROL_REPORT_TIMEOUT_S", "1.25")
    monkeypatch.setattr(root_client_module.httpx, "Client", _Client)
    client = RootHttpClient(base_url="https://api.example.test")

    assert client.hub_control_report(payload={"ok": True}) == {"ok": True}
    assert captured["timeout"] == 1.25


def test_hub_lifecycle_report_uses_dedicated_endpoint_and_timeout(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def _request(_self, method, path, **kwargs):
        captured.update(method=method, path=path, **kwargs)
        return {"ok": True}

    monkeypatch.setenv("ADAOS_HUB_LIFECYCLE_REPORT_TIMEOUT_S", "1.5")
    monkeypatch.setattr(RootHttpClient, "_request", _request)
    client = RootHttpClient(base_url="https://api.example.test")

    assert client.hub_lifecycle_report(payload={"revision": 7}) == {"ok": True}
    assert captured["method"] == "POST"
    assert captured["path"] == "/v1/hub/lifecycle/report"
    assert captured["json"] == {"revision": 7}
    assert captured["timeout"] == 1.5


def test_draft_push_sends_vcs_commit_message(monkeypatch) -> None:
    captured: list[tuple[str, str, dict]] = []
    client = RootHttpClient(base_url="https://api.example.test")

    def _request(_self, method, path, **kwargs):
        captured.append((method, path, dict(kwargs.get("json") or {})))
        return {"ok": True, "stored_path": "draft/path", "commit": "abc123"}

    monkeypatch.setattr(RootHttpClient, "_request", _request)

    client.push_skill_draft(
        name="demo_skill",
        archive_b64="eA==",
        node_id="node-1",
        sha256="sha",
        message="Builder generated a form",
    )
    client.push_scenario_draft(
        name="demo_scenario",
        archive_b64="eA==",
        node_id="node-1",
        sha256="sha",
        message="Builder generated a dashboard",
    )

    assert captured[0][1:] == (
        "/v1/skills/draft",
        {
            "name": "demo_skill",
            "archive_b64": "eA==",
            "node_id": "node-1",
            "sha256": "sha",
            "message": "Builder generated a form",
        },
    )
    assert captured[1][1:] == (
        "/v1/scenarios/draft",
        {
            "name": "demo_scenario",
            "archive_b64": "eA==",
            "node_id": "node-1",
            "sha256": "sha",
            "message": "Builder generated a dashboard",
        },
    )
