from __future__ import annotations

import base64
import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from adaos.domain.capability_binding_state import (
    BindingDefinition,
    CapabilityBindingStateContractError,
)
from adaos.domain.integration_ingress import (
    IngressProfile,
    RoutedIngressEnvelope,
)
from adaos.services.integrations.ingress import (
    GOOGLE_ISSUER_REF,
    GOOGLE_OAUTH_INGRESS_PROFILE_REF,
    LOCAL_DEVELOPMENT_ENVIRONMENT_REF,
    LOCAL_GOOGLE_OAUTH_CALLBACK_URI,
    PUBLIC_CONNECTED_ENVIRONMENT_REF,
    PUBLIC_GOOGLE_OAUTH_CALLBACK_URI,
    YANDEX_ISSUER_REF,
    YANDEX_OAUTH_INGRESS_PROFILE_REF,
    IntegrationIngressBroker,
    IntegrationIngressError,
    bind_ingress_materialization,
    broker_from_context,
    google_oauth_ingress_profile,
    ingress_environment_for_http_route,
    materialize_google_oauth_endpoint,
    public_google_oauth_callback_uri,
)
from adaos.apps.api import provider_oauth
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.providers.yandex_disk import YandexDiskOAuth, YandexDiskOAuthError
from adaos.services.storage.file_source_providers import file_source_owner_ref
from adaos.services.storage import cloud_connections, cloud_file_mounts


class Vault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str, *, default=None, scope="profile"):
        return self.values.get(key, default)

    def put(self, key: str, value: str, *, scope="profile", meta=None) -> None:
        self.values[key] = value

    def delete(self, key: str, *, scope="profile") -> None:
        self.values.pop(key, None)

    def list(self, *, scope="profile") -> list[dict]:
        return [{"key": key, "meta": {}} for key in sorted(self.values)]


def _begin(broker: IntegrationIngressBroker) -> dict:
    return broker.begin_authorization(
        provider_connection_ref="provider-connection:test",
        binding_instance_ref="binding-instance:test",
        application_ref="application:test",
        subject_ref="user:owner",
        return_intent="application.connection.refresh",
        correlation={"provider": "test", "release_digest": "sha256:" + "a" * 64},
    )


def test_ingress_profile_is_canonical_and_unknown_fields_fail_closed() -> None:
    profile = google_oauth_ingress_profile()

    assert profile.profile_ref == GOOGLE_OAUTH_INGRESS_PROFILE_REF
    assert profile.to_dict()["verification"]["pkce"] == "S256"
    invalid = {**profile.to_dict(), "callback_url": "https://attacker.test/callback"}
    with pytest.raises(CapabilityBindingStateContractError, match="Additional properties"):
        IngressProfile.from_mapping(invalid)


def test_portable_binding_declares_ingress_port_but_rejects_physical_route() -> None:
    binding = BindingDefinition.create(
        binding_definition_ref="binding-definition:test",
        version="1.0.0",
        capability_ref="capability:test",
        capability_version="1.0.0",
        entry_protocol="adaos.tool.v1",
        implementation_entrypoint="test.provider",
        state_support=(),
        modes=("production",),
        environment_constraints={"profile_classes": ["local"], "provider_features": []},
        authority_requirements=(),
        conformance_obligations=(),
        ingress_ports=(
            {
                "name": "authorization_return",
                "profile_ref": GOOGLE_OAUTH_INGRESS_PROFILE_REF,
                "required_guarantees": {"single_use": True, "local_acceptance": True},
            },
        ),
    )
    assert binding.to_dict()["ingress_ports"][0]["name"] == "authorization_return"

    with pytest.raises(CapabilityBindingStateContractError, match="physical ingress route"):
        BindingDefinition.create(
            binding_definition_ref="binding-definition:bad-route",
            version="1.0.0",
            capability_ref="capability:test",
            capability_version="1.0.0",
            entry_protocol="https://integrations.inimatic.com/v1/oauth/callback/cbp_bad_route",
            implementation_entrypoint="test.provider",
            state_support=(),
            modes=("production",),
            environment_constraints={"profile_classes": ["local"], "provider_features": []},
            authority_requirements=(),
            conformance_obligations=(),
        )


def test_loopback_attempt_survives_broker_restart_and_is_single_use() -> None:
    vault = Vault()
    broker = IntegrationIngressBroker(
        vault=vault,
        environment_profile_ref=LOCAL_DEVELOPMENT_ENVIRONMENT_REF,
        clock=lambda: 2_000_000_000.0,
    )
    started = _begin(broker)

    assert started["redirect_uri"] == LOCAL_GOOGLE_OAUTH_CALLBACK_URI
    assert started["attempt"]["state_hash"] != started["state"]
    assert started["state"] not in json.dumps(started["attempt"])

    restarted = IntegrationIngressBroker(
        vault=vault,
        environment_profile_ref=LOCAL_DEVELOPMENT_ENVIRONMENT_REF,
        clock=lambda: 2_000_000_001.0,
    )
    consumed = restarted.consume_authorization(
        state=started["state"],
        expected_profile_ref=GOOGLE_OAUTH_INGRESS_PROFILE_REF,
        expected_issuer_ref=GOOGLE_ISSUER_REF,
        expected_attempt_ref=started["attempt"]["attempt_ref"],
    )
    assert consumed["correlation"]["provider"] == "test"
    assert consumed["code_verifier"] == started["code_verifier"]
    with pytest.raises(IntegrationIngressError, match="oauth_state_replayed"):
        restarted.consume_authorization(
            state=started["state"],
            expected_profile_ref=GOOGLE_OAUTH_INGRESS_PROFILE_REF,
            expected_issuer_ref=GOOGLE_ISSUER_REF,
        )


def test_attempt_expiry_and_wrong_issuer_fail_closed() -> None:
    now = [2_000_000_000.0]
    broker = IntegrationIngressBroker(vault=Vault(), clock=lambda: now[0])
    expired = _begin(broker)
    now[0] += 601
    with pytest.raises(IntegrationIngressError, match="oauth_state_expired"):
        broker.consume_authorization(
            state=expired["state"],
            expected_profile_ref=GOOGLE_OAUTH_INGRESS_PROFILE_REF,
            expected_issuer_ref=GOOGLE_ISSUER_REF,
        )

    current = _begin(broker)
    with pytest.raises(IntegrationIngressError, match="oauth_issuer_mismatch"):
        broker.consume_authorization(
            state=current["state"],
            expected_profile_ref=GOOGLE_OAUTH_INGRESS_PROFILE_REF,
            expected_issuer_ref="issuer:other",
        )


@pytest.mark.parametrize(("profile_ref", "issuer_ref", "callback_uri"), [
    (GOOGLE_OAUTH_INGRESS_PROFILE_REF, GOOGLE_ISSUER_REF, PUBLIC_GOOGLE_OAUTH_CALLBACK_URI),
    (YANDEX_OAUTH_INGRESS_PROFILE_REF, YANDEX_ISSUER_REF,
     "https://integrations.inimatic.com/v1/oauth/callback/cbp_yandex_oauth_primary"),
])
def test_public_attempt_registers_only_hashed_rendezvous_and_decrypts_envelope(
    profile_ref, issuer_ref, callback_uri,
) -> None:
    captured: list[dict] = []
    now = 2_000_000_000.0

    class Registrar:
        def register_attempt(self, projection):
            root_now = now - 45
            expiry = datetime.fromisoformat(projection["expires_at"]).timestamp()
            assert 1 <= expiry - root_now <= 600
            captured.append(dict(projection))
            return {"ok": True}

    vault = Vault()
    broker = IntegrationIngressBroker(
        vault=vault,
        profile_ref=profile_ref,
        environment_profile_ref=PUBLIC_CONNECTED_ENVIRONMENT_REF,
        clock=lambda: now,
        public_registrar=Registrar(),
    )
    started = _begin(broker)

    assert started["redirect_uri"] == callback_uri
    assert len(captured) == 1
    projection = captured[0]
    assert projection["profile_ref"] == profile_ref
    assert projection["issuer_ref"] == issuer_ref
    assert projection["zone_id"] == "us"
    assert projection["state_hash"] == started["state_hash"]
    assert started["state"] not in json.dumps(projection)

    public_key = serialization.load_pem_public_key(
        projection["delivery_public_key_pem"].encode("ascii")
    )
    content_key = AESGCM.generate_key(bit_length=256)
    nonce = b"0123456789ab"
    payload = json.dumps(
        {
            "attempt_ref": projection["attempt_ref"],
            "profile_ref": projection["profile_ref"],
            "state": started["state"],
            "code": "authorization-code",
            "error": "",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    aad = (
        f"{projection['attempt_ref']}\0{projection['zone_id']}\0"
        f"{projection['route_binding_ref']}\0{projection['generation']}"
    ).encode("utf-8")
    encrypted = AESGCM(content_key).encrypt(nonce, payload, aad)
    encrypted_key = public_key.encrypt(
        content_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    envelope = RoutedIngressEnvelope.create(
        envelope_ref="ingress-envelope:test",
        attempt_ref=projection["attempt_ref"],
        endpoint_ref=projection["endpoint_ref"],
        endpoint_revision=projection["endpoint_revision"],
        profile_ref=projection["profile_ref"],
        issuer_ref=projection["issuer_ref"],
        zone_id=projection["zone_id"],
        audience=projection["route_binding_ref"],
        route_binding_ref=projection["route_binding_ref"],
        generation=projection["generation"],
        issued_at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        expires_at=datetime.fromtimestamp(now + 120, tz=timezone.utc).isoformat(),
        algorithm="RSA-OAEP-256+A256GCM",
        encrypted_key=base64.urlsafe_b64encode(encrypted_key).decode().rstrip("="),
        nonce=base64.urlsafe_b64encode(nonce).decode().rstrip("="),
        ciphertext=base64.urlsafe_b64encode(encrypted[:-16]).decode().rstrip("="),
        auth_tag=base64.urlsafe_b64encode(encrypted[-16:]).decode().rstrip("="),
    )
    decrypted = broker.decrypt_routed_envelope(envelope.to_dict())
    assert decrypted["state"] == started["state"]
    assert decrypted["code"] == "authorization-code"

    invalid_cases = (
        ("profile_ref", "ingress-profile:oauth.other@1", "profile_mismatch"),
        ("issuer_ref", "issuer:other", "issuer_mismatch"),
        ("zone_id", "ru", "zone_mismatch"),
        ("endpoint_ref", "ingress-endpoint:other", "endpoint_mismatch"),
        ("endpoint_revision", 2, "generation_mismatch"),
        ("audience", "ingress-route:other", "audience_mismatch"),
        ("route_binding_ref", "ingress-route:other", "route_mismatch"),
        ("generation", 2, "generation_mismatch"),
        (
            "expires_at",
            datetime.fromtimestamp(now - 1, tz=timezone.utc).isoformat(),
            "envelope_expired",
        ),
    )
    unsigned = envelope.to_dict()
    unsigned.pop("envelope_digest")
    for field, replacement, error in invalid_cases:
        changed = RoutedIngressEnvelope.create(**{**unsigned, field: replacement})
        with pytest.raises(IntegrationIngressError, match=error):
            broker.decrypt_routed_envelope(changed.to_dict())


def test_public_endpoint_materialization_is_zone_aware_and_portable_profile_is_not() -> None:
    central = materialize_google_oauth_endpoint(
        PUBLIC_CONNECTED_ENVIRONMENT_REF,
        zone_id="eu",
    ).to_dict()
    ru = materialize_google_oauth_endpoint(
        PUBLIC_CONNECTED_ENVIRONMENT_REF,
        zone_id="ru",
    ).to_dict()

    assert central["callback_uri"] == PUBLIC_GOOGLE_OAUTH_CALLBACK_URI
    assert central["zone_id"] == "eu"
    assert central["endpoint_ref"] == "ingress-endpoint:google-oauth-public-eu"
    assert ru["callback_uri"] == public_google_oauth_callback_uri("ru")
    assert ru["callback_uri"].startswith("https://ru.integrations.inimatic.com/")
    assert ru["zone_id"] == "ru"
    assert ru["route_binding_ref"] == "ingress-route:google-oauth-public-ru"
    assert central["profile_ref"] == ru["profile_ref"]
    assert central["profile_digest"] == ru["profile_digest"]


def test_public_broker_registers_the_selected_zone() -> None:
    captured: list[dict] = []

    class Registrar:
        def register_attempt(self, projection):
            captured.append(dict(projection))
            return {"ok": True}

    broker = IntegrationIngressBroker(
        vault=Vault(),
        environment_profile_ref=PUBLIC_CONNECTED_ENVIRONMENT_REF,
        zone_id="ru",
        clock=lambda: 2_000_000_000.0,
        public_registrar=Registrar(),
    )
    started = _begin(broker)

    assert started["redirect_uri"] == public_google_oauth_callback_uri("ru")
    assert started["attempt"]["zone_id"] == "ru"
    assert captured[0]["zone_id"] == "ru"


def test_yandex_root_login_keeps_legacy_mounts_and_accounts_separate(tmp_path, monkeypatch) -> None:
    from adaos.services import agent_context

    def reply(data):
        response = SimpleNamespace(status_code=200, content=json.dumps(data).encode(), json=lambda: data)
        class Result:
            def __enter__(self):
                return response

            def __exit__(self, *_args):
                pass
        return Result()

    class Transport:
        exchanges = []

        def post(self, url, *, auth, data, **kwargs):
            assert url == "https://oauth.yandex.ru/token"
            assert auth == ("managed-yandex-client", "managed-yandex-secret")
            assert kwargs["allow_redirects"] is False
            self.exchanges.append(data)
            code = data.get("code", "refreshed")
            return reply({"access_token": code, "refresh_token": "refresh-" + code, "expires_in": 600,
                          "scope": "cloud_api:disk.read cloud_api:disk.info"})

        def get(self, url, *, headers, **kwargs):
            assert url == "https://cloud-api.yandex.net/v1/disk"
            personal = headers["Authorization"] == "OAuth another-account"
            return reply({"user": {"uid": "user-2" if personal else "user-1",
                                   "login": "personal" if personal else "work"}})

    captured = []
    registrar = SimpleNamespace(register_attempt=lambda projection: captured.append(projection))
    vault = Vault()
    now = [2_000_000_000.0]
    request_clock = lambda: now[0]
    broker = IntegrationIngressBroker(vault=vault, profile_ref=YANDEX_OAUTH_INGRESS_PROFILE_REF,
                                      environment_profile_ref=PUBLIC_CONNECTED_ENVIRONMENT_REF,
                                      zone_id="ru", public_registrar=registrar, clock=request_clock)
    owner_ref = file_source_owner_ref("node-a")
    oauth = YandexDiskOAuth(state_dir=tmp_path, owner_ref=owner_ref, vault=vault,
                            ingress=broker, transport=Transport(), clock=request_clock)
    monkeypatch.setenv("ADAOS_YANDEX_OAUTH_CLIENT_ID", "managed-yandex-client")
    monkeypatch.setenv("ADAOS_YANDEX_OAUTH_CLIENT_SECRET", "managed-yandex-secret")
    monkeypatch.setattr(cloud_connections, "_client_path", lambda: tmp_path / "rclone")
    monkeypatch.setattr(cloud_connections.CloudConnections, "_yandex", lambda *_args, **_kwargs: oauth)

    connections = cloud_connections.CloudConnections(tmp_path, owner_ref=owner_ref)
    legacy = '[disk]\ntype = yandex\ntoken = {"access_token":"legacy-access"}\n'
    primary, alias = sorted([connections.adopt("yandex", legacy), connections.adopt("yandex", legacy)])
    for existing in (primary, alias):
        atomic_write_json(oauth.root / f"{existing}.account.json", {"identity": "user-1", "label": "work"})
    mounted_before_reconnect = connections.mount("yandex", alias)
    assert mounted_before_reconnect.account_id is None

    def begin():
        started = connections.start("yandex")
        parsed = urlsplit(started["url"])
        query = parse_qs(parsed.query)
        assert parsed.netloc == "oauth.yandex.ru"
        assert query["redirect_uri"] == ["https://ru.integrations.inimatic.com/v1/oauth/callback/cbp_yandex_oauth_primary"]
        assert query["force_confirm"] == ["yes"]
        assert query["code_challenge_method"] == ["S256"]
        assert "client_secret" not in query
        assert captured[-1]["issuer_ref"] == YANDEX_ISSUER_REF
        assert query["state"][0] not in json.dumps(captured[-1])
        assert connections.status("yandex", started["connection_id"]) == {"status": "waiting"}
        return started["connection_id"], query, captured[-1]["attempt_ref"]

    def connect(code):
        login_id, query, attempt_ref = begin()
        result = oauth.complete_authorization(state=query["state"][0], code=code, error="",
                                              expected_attempt_ref=attempt_ref)
        assert oauth.transport.exchanges[-1]["code_verifier"]
        assert connections.status("yandex", login_id)["connection_id"] == result["connection_id"]
        return result["connection_id"]

    assert connect("work-account") == primary
    other = connect("another-account")
    assert other != primary
    assert connections.accounts("yandex") == [{"id": other, "label": "personal"}, {"id": primary, "label": "work"}]
    assert connections.mount("yandex", alias).account_id == primary
    assert "work-account" not in mounted_before_reconnect.config.read_text(encoding="utf-8")

    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="node-a")))
    monkeypatch.setattr(YandexDiskOAuth, "from_context", lambda *_args, **_kwargs: oauth)
    monkeypatch.setattr(cloud_file_mounts, "_rclone", lambda *_args, credential_environment: credential_environment)
    rclone_env = mounted_before_reconnect._run([], 1024)
    assert json.loads(rclone_env["RCLONE_CONFIG_ADAOS_TOKEN"])["access_token"] == "work-account"
    assert "refresh_token" not in rclone_env["RCLONE_CONFIG_ADAOS_TOKEN"]

    now[0] += 550
    assert json.loads(oauth.file_source_token(primary))["access_token"] == "refreshed"
    assert oauth.transport.exchanges[-1]["refresh_token"] == "refresh-work-account"

    login_id, query, attempt_ref = begin()
    connections.cancel("yandex", login_id)
    with pytest.raises(YandexDiskOAuthError, match="file_source_authorization_closed"):
        oauth.complete_authorization(state=query["state"][0], code="cancelled", error="",
                                     expected_attempt_ref=attempt_ref)
    assert connections.status("yandex", login_id) == {"status": "cancelled"}

    login_id, _query, _attempt_ref = begin()
    now[0] = datetime.fromisoformat(captured[-1]["expires_at"]).timestamp()
    assert connections.status("yandex", login_id) == {"status": "failed", "reason": "oauth_attempt_expired"}


def test_root_routed_tool_call_selects_zonal_public_materialization() -> None:
    ctx = SimpleNamespace(
        credential_vault=Vault(),
        config=SimpleNamespace(
            zone_id="ru",
            subnet_id="sn_test",
            root_settings=SimpleNamespace(
                base_url="https://ru.api.inimatic.com",
                token="root-token",
            ),
        ),
        settings=SimpleNamespace(
            api_base="https://ru.api.inimatic.com",
            root_token="root-token",
            subnet_id="sn_test",
        ),
    )

    assert (
        ingress_environment_for_http_route({"X-AdaOS-Route": "root-routed"})
        == PUBLIC_CONNECTED_ENVIRONMENT_REF
    )
    assert (
        ingress_environment_for_http_route({})
        == LOCAL_DEVELOPMENT_ENVIRONMENT_REF
    )

    with bind_ingress_materialization(
        PUBLIC_CONNECTED_ENVIRONMENT_REF,
        zone_id="ru",
    ):
        routed = broker_from_context(ctx)
        assert routed.endpoint.callback_uri == public_google_oauth_callback_uri("ru")
        assert routed.endpoint.to_dict()["zone_id"] == "ru"

    local = broker_from_context(ctx)
    assert local.endpoint.callback_uri == LOCAL_GOOGLE_OAUTH_CALLBACK_URI


@pytest.mark.parametrize(("name", "profile_ref", "issuer_ref"), [
    ("google", GOOGLE_OAUTH_INGRESS_PROFILE_REF, GOOGLE_ISSUER_REF),
    ("yandex", YANDEX_OAUTH_INGRESS_PROFILE_REF, YANDEX_ISSUER_REF),
])
def test_public_delivery_returns_digest_addressed_exact_acknowledgement(monkeypatch, name, profile_ref, issuer_ref) -> None:
    now = 2_000_000_000.0
    envelope = RoutedIngressEnvelope.create(
        envelope_ref="ingress-envelope:test",
        attempt_ref="callback-attempt:test",
        endpoint_ref=f"ingress-endpoint:{name}-oauth-public-us",
        endpoint_revision=1,
        profile_ref=profile_ref,
        issuer_ref=issuer_ref,
        zone_id="us",
        audience=f"ingress-route:{name}-oauth-public-us",
        route_binding_ref=f"ingress-route:{name}-oauth-public-us",
        generation=1,
        issued_at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        expires_at=datetime.fromtimestamp(now + 120, tz=timezone.utc).isoformat(),
        algorithm="RSA-OAEP-256+A256GCM",
        encrypted_key="e" * 32,
        nonce="n" * 12,
        ciphertext="ciphertext",
        auth_tag="t" * 16,
    ).to_dict()

    class Broker:
        def decrypt_routed_envelope(self, _envelope):
            return {
                "profile_ref": profile_ref,
                "attempt_ref": "callback-attempt:test",
                "state": "state",
                "code": "code",
                "error": "",
            }

    def select_broker(_ctx, **kwargs):
        assert kwargs["profile_ref"] == profile_ref
        adapter = Broker()
        adapter.profile_ref = profile_ref
        return adapter

    monkeypatch.setattr(provider_oauth, "broker_from_context", select_broker)
    scheduled: list[str] = []
    monkeypatch.setattr(provider_oauth, "_schedule_oauth_delivery", lambda _ctx, key: scheduled.append(key))
    vault = Vault()

    response = asyncio.run(
        provider_oauth.deliver_oauth_ingress(
            envelope=envelope,
            ctx=SimpleNamespace(credential_vault=vault),
        )
    )
    acknowledgement = json.loads(response.body)

    assert response.status_code == 200
    assert acknowledgement["schema"] == "adaos.integration.ingress_acknowledgement.v1"
    assert acknowledgement["envelope_ref"] == envelope["envelope_ref"]
    assert acknowledgement["attempt_ref"] == envelope["attempt_ref"]
    assert acknowledgement["status"] == "accepted"
    assert acknowledgement["ack_digest"].startswith("sha256:")
    assert len(scheduled) == 1

    repeated = asyncio.run(
        provider_oauth.deliver_oauth_ingress(
            envelope=envelope,
            ctx=SimpleNamespace(credential_vault=vault),
        )
    )
    assert json.loads(repeated.body) == acknowledgement
    assert len(scheduled) == 2


def test_pending_public_delivery_is_recovered_after_restart(monkeypatch) -> None:
    now = 2_000_000_000.0
    envelope = RoutedIngressEnvelope.create(
        envelope_ref="ingress-envelope:recover",
        attempt_ref="callback-attempt:recover",
        endpoint_ref="ingress-endpoint:google-oauth-public-us",
        endpoint_revision=1,
        profile_ref=GOOGLE_OAUTH_INGRESS_PROFILE_REF,
        issuer_ref=GOOGLE_ISSUER_REF,
        zone_id="us",
        audience="ingress-route:google-oauth-public-us",
        route_binding_ref="ingress-route:google-oauth-public-us",
        generation=1,
        issued_at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        expires_at=datetime.fromtimestamp(now + 120, tz=timezone.utc).isoformat(),
        algorithm="RSA-OAEP-256+A256GCM",
        encrypted_key="e" * 32,
        nonce="n" * 12,
        ciphertext="ciphertext",
        auth_tag="t" * 16,
    ).to_dict()
    vault = Vault()
    store = provider_oauth.OAuthIngressDeliveryStore(vault, clock=lambda: now)
    accepted = store.accept(envelope)
    scheduled: list[str] = []
    monkeypatch.setattr(provider_oauth, "_delivery_store", lambda _ctx: store)
    monkeypatch.setattr(provider_oauth, "_schedule_oauth_delivery", lambda _ctx, key: scheduled.append(key))

    provider_oauth.schedule_pending_oauth_ingress_recovery(
        SimpleNamespace(credential_vault=vault)
    )
    for _ in range(100):
        if scheduled:
            break
        import time

        time.sleep(0.001)

    assert scheduled == [accepted["delivery_key"]]

