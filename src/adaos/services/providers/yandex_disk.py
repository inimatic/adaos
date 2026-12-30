"""Root-routed, node-owned OAuth for read-only Yandex Disk sources."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urlencode

import requests

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.integrations.ingress import (
    PUBLIC_CONNECTED_ENVIRONMENT_REF,
    YANDEX_ISSUER_REF,
    YANDEX_OAUTH_INGRESS_PROFILE_REF,
    IntegrationIngressBroker,
    broker_from_context,
)
from adaos.services.storage.file_source_providers import file_source_owner_ref


_OAUTH_ORIGIN = "https://oauth.yandex.ru"
_DISK_METADATA_URL = "https://cloud-api.yandex.net/v1/disk"
_SCOPES = ("cloud_api:disk.read", "cloud_api:disk.info")
_ACCOUNT_ID = re.compile(r"[a-f0-9]{32}")
_PURPOSE = "node_file_sources"
_LOGIN_TTL_SECONDS = 600


class YandexDiskOAuthError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _json_request(request, url: str, *, error_code: str, **kwargs) -> dict:
    try:
        with request(url, timeout=(5, 15), allow_redirects=False, **kwargs) as response:
            if response.status_code != 200 or len(response.content) > 256 * 1024:
                raise YandexDiskOAuthError(error_code)
            data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise YandexDiskOAuthError(error_code) from exc
    if not isinstance(data, dict):
        raise YandexDiskOAuthError(error_code)
    return data


def yandex_disk_identity(access_token: str, *, transport=requests) -> tuple[str, str]:
    data = _json_request(transport.get, _DISK_METADATA_URL,
                         error_code="file_source_account_unavailable",
                         params={"fields": "user"}, headers={"Authorization": f"OAuth {access_token}"})
    user = data.get("user")
    if not isinstance(user, dict):
        raise YandexDiskOAuthError("file_source_account_unavailable")
    label = str(user.get("login") or "").strip()
    identity = str(user.get("uid") or label.casefold()).strip()
    if (not label or not identity or len(identity) > 256 or len(label) > 128
            or any(ord(char) < 32 for char in label + identity)):
        raise YandexDiskOAuthError("file_source_account_unavailable")
    return identity, label


def yandex_account_record(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class YandexDiskOAuth:
    """Keep long-lived credentials on the source's owning node."""

    def __init__(self, *, state_dir: Path, owner_ref: str, vault: Any,
                 ingress: IntegrationIngressBroker | None = None, transport=requests, clock=time.time):
        self.root = state_dir / "storage" / "cloud_connections" / "yandex"
        self.owner_ref = owner_ref
        self.vault = vault
        self._ingress = ingress
        self.transport = transport
        self.clock = clock

    @property
    def ingress(self) -> IntegrationIngressBroker:
        if self._ingress is None:
            raise YandexDiskOAuthError("file_source_yandex_callback_unavailable")
        return self._ingress

    @classmethod
    def from_context(cls, ctx: Any, *, ingress: IntegrationIngressBroker | None = None) -> YandexDiskOAuth:
        return cls(state_dir=ctx.paths.state_dir(), owner_ref=file_source_owner_ref(ctx.config.node_id),
                   vault=ctx.credential_vault, ingress=ingress)

    def _client(self) -> tuple[str, str]:
        client_id = os.getenv("ADAOS_YANDEX_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.getenv("ADAOS_YANDEX_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            client_id = self.vault.get("provider:yandex.oauth:client_id", default=None)
            client_secret = self.vault.get("provider:yandex.oauth:client_secret", default=None)
        if not client_id or not client_secret:
            raise YandexDiskOAuthError("file_source_yandex_configuration_missing")
        return str(client_id), str(client_secret)

    def _key(self, record_type: str, identity: str) -> str:
        if not _ACCOUNT_ID.fullmatch(identity):
            raise YandexDiskOAuthError("file_source_connection_invalid")
        return f"provider:yandex.disk:{record_type}:{self.owner_ref}:{identity}"

    def _read(self, key: str) -> dict:
        value = self.vault.get(key, default=None)
        return json.loads(value) if value else {}

    def _write(self, key: str, record: dict) -> None:
        self.vault.put(key, json.dumps(record), meta={"provider_id": "yandex.disk"})

    def begin_file_source_login(self, login_id: str) -> str:
        client_id, _ = self._client()
        key = self._key("login", login_id)
        self._write(key, {"status": "waiting", "expires_at": self.clock() + _LOGIN_TTL_SECONDS})
        try:
            authorization = self.ingress.begin_authorization(
                provider_connection_ref=f"provider-connection:yandex-disk:{login_id}",
                binding_instance_ref="binding-instance:yandex-disk-file-source",
                application_ref="application:adaos_file_sources",
                subject_ref=self.owner_ref,
                return_intent="connect-file-source",
                correlation={"purpose": _PURPOSE, "owner_ref": self.owner_ref, "login_id": login_id,
                             "client_id": client_id},
            )
        except Exception:
            self.vault.delete(key)
            raise
        query = urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": authorization["redirect_uri"],
            "scope": " ".join(_SCOPES), "force_confirm": "yes", "state": authorization["state"],
            "code_challenge": authorization["code_challenge"], "code_challenge_method": "S256",
        })
        return f"{_OAUTH_ORIGIN}/authorize?{query}"

    def file_source_login_status(self, login_id: str) -> dict:
        entry = self._read(self._key("login", login_id))
        if not entry:
            raise YandexDiskOAuthError("file_source_connection_unavailable")
        if entry["status"] == "waiting" and self.clock() >= entry["expires_at"]:
            return {"status": "failed", "reason": "oauth_attempt_expired"}
        return {key: entry[key] for key in ("status", "connection_id", "label", "reason") if key in entry}

    def cancel_file_source_login(self, login_id: str) -> None:
        key = self._key("login", login_id)
        with mutation_lock(self.root / f"{login_id}.login.lock", timeout_s=25):
            if self.file_source_login_status(login_id)["status"] == "waiting":
                self._write(key, {"status": "cancelled"})

    def _exchange(self, client: tuple[str, str], *, error_code: str, **grant: str) -> dict:
        token = _json_request(self.transport.post, _OAUTH_ORIGIN + "/token", error_code=error_code,
                              auth=client, data=grant)
        access_token = token.get("access_token")
        refresh_token = token.get("refresh_token")
        expires_in = token.get("expires_in")
        if (not isinstance(access_token, str) or not access_token or any(char.isspace() for char in access_token)
                or refresh_token is not None and not isinstance(refresh_token, str)
                or type(expires_in) is not int or not 1 <= expires_in <= 366 * 86400):
            raise YandexDiskOAuthError(error_code)
        if token.get("scope") and not set(_SCOPES).issubset(str(token["scope"]).split()):
            raise YandexDiskOAuthError("oauth_required_scope_missing")
        return {"client_id": client[0], "access_token": access_token, "refresh_token": refresh_token,
                "expires_at": self.clock() + expires_in}

    def complete_authorization(self, *, state: str, code: str, error: str,
                               expected_attempt_ref: str) -> dict:
        authorization = self.ingress.consume_authorization(
            state=state, expected_profile_ref=YANDEX_OAUTH_INGRESS_PROFILE_REF,
            expected_issuer_ref=YANDEX_ISSUER_REF, expected_attempt_ref=expected_attempt_ref,
        )
        correlation = authorization["correlation"]
        if correlation.get("purpose") != _PURPOSE or correlation.get("owner_ref") != self.owner_ref:
            raise YandexDiskOAuthError("oauth_provider_mismatch")
        login_id = str(correlation.get("login_id") or "")
        key = self._key("login", login_id)
        with mutation_lock(self.root / f"{login_id}.login.lock", timeout_s=25):
            if self.file_source_login_status(login_id)["status"] != "waiting":
                raise YandexDiskOAuthError("file_source_authorization_closed")
            try:
                if error or not code:
                    raise YandexDiskOAuthError("oauth_authorization_denied")
                client = self._client()
                if client[0] != correlation.get("client_id"):
                    raise YandexDiskOAuthError("file_source_yandex_configuration_changed")
                token = self._exchange(client, error_code="file_source_authorization_failed",
                                       grant_type="authorization_code", code=code,
                                       code_verifier=authorization["code_verifier"])
                result = self._install_account(token)
            except YandexDiskOAuthError as exc:
                self._write(key, {"status": "failed", "reason": exc.code})
                self.ingress.record_outcome(authorization["attempt"], "denied")
                raise
            self._write(key, {"status": "connected", **result})
            self.ingress.record_outcome(authorization["attempt"], "accepted")
            return {"ok": True, "provider_id": "yandex.disk", **result}

    def _install_account(self, token: dict) -> dict[str, str]:
        identity, label = yandex_disk_identity(token["access_token"], transport=self.transport)
        fallback_id = hashlib.sha256(f"{self.owner_ref}\0{identity}".encode()).hexdigest()[:32]
        with mutation_lock(self.root / f"{fallback_id}.identity.lock", timeout_s=25):
            aliases = {}
            for path in sorted(self.root.glob("*.account.json"))[:100]:
                connection_id = path.name.removesuffix(".account.json")
                account = yandex_account_record(path)
                if (_ACCOUNT_ID.fullmatch(connection_id) and account.get("identity") == identity
                        and account.get("owner_ref", self.owner_ref) == self.owner_ref):
                    aliases[connection_id] = account
            canonical_ids = [
                account_id for account in aliases.values()
                if account.get("authority") == "adaos"
                and isinstance(account_id := account.get("canonical_id"), str) and account_id in aliases
            ]
            connection_id = min(canonical_ids or list(aliases) or [fallback_id])
            key = self._key("account", connection_id)
            with mutation_lock(self.root / f"{connection_id}.account.lock", timeout_s=25):
                previous = self._read(key)
                if not token["refresh_token"] and previous.get("client_id") == token["client_id"]:
                    token["refresh_token"] = previous.get("refresh_token")
                if not token["refresh_token"]:
                    raise YandexDiskOAuthError("oauth_refresh_token_missing")
                self._write(key, token)
                details = {"label": label, "identity": identity, "owner_ref": self.owner_ref,
                           "authority": "adaos", "canonical_id": connection_id}
                atomic_write_json(self.root / f"{connection_id}.account.json", details)
                for alias in aliases.keys() - {connection_id}:
                    atomic_write_json(self.root / f"{alias}.account.json", details)
        return {"connection_id": connection_id, "label": label}

    def file_source_token(self, connection_id: str) -> str:
        key = self._key("account", connection_id)
        with mutation_lock(self.root / f"{connection_id}.account.lock", timeout_s=25):
            token = self._read(key)
            if not token:
                raise YandexDiskOAuthError("file_source_yandex_reconnect_required")
            if token["expires_at"] <= self.clock() + 60:
                client = self._client()
                if client[0] != token["client_id"]:
                    raise YandexDiskOAuthError("file_source_yandex_reconnect_required")
                refreshed = self._exchange(client, error_code="file_source_yandex_reconnect_required",
                                           grant_type="refresh_token", refresh_token=token["refresh_token"])
                refreshed["refresh_token"] = refreshed["refresh_token"] or token["refresh_token"]
                self._write(key, refreshed)
                token = refreshed
        return json.dumps({"access_token": token["access_token"], "token_type": "Bearer",
                           "expiry": datetime.fromtimestamp(token["expires_at"], tz=UTC).isoformat()})


def yandex_ingress(ctx: Any) -> IntegrationIngressBroker:
    return broker_from_context(ctx, profile_ref=YANDEX_OAUTH_INGRESS_PROFILE_REF,
                               environment_profile_ref=PUBLIC_CONNECTED_ENVIRONMENT_REF)
