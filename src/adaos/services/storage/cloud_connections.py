"""Manage node-owned cloud logins and browse folders before publishing a source."""

from __future__ import annotations

import configparser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import RLock
from urllib.parse import urlsplit
from uuid import uuid4

from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.integrations.ingress import IntegrationIngressError
from adaos.services.providers.google_drive import GoogleDriveProvider
from adaos.services.providers.yandex_disk import YandexDiskOAuth, YandexDiskOAuthError, yandex_disk_identity, yandex_ingress

from .cloud_file_mounts import CloudFileMount, rclone_environment
from .file_mounts import FileMountError, MAX_DIRECTORY_PAGE
from .file_source_providers import CLOUD_PROVIDERS


REMOTE = "adaos"
_ID = re.compile(r"[a-f0-9]{32}")
_CLIENT_FIELD = re.compile(r"[a-zA-Z0-9._-]{1,256}")
_LOCK = RLock()


def _client_path() -> Path:
    executable = shutil.which("rclone")
    if not executable:
        raise FileMountError("file_mount_cloud_client_unavailable")
    return Path(executable).resolve(strict=True)


def _provider(provider: str) -> str:
    if provider not in CLOUD_PROVIDERS:
        raise FileMountError("file_source_provider_invalid")
    return provider


def _read_connection(path: Path) -> configparser.SectionProxy:
    parser = configparser.ConfigParser(interpolation=None)
    with path.open(encoding="utf-8") as source:
        parser.read_file(source)
    section = parser[REMOTE]
    backend = section["type"]
    if (backend != path.parent.name or backend not in CLOUD_PROVIDERS
            or backend != "webdav" and not json.loads(section["token"]).get("access_token")
            or backend == "webdav" and not section.get("url")):
        raise ValueError("Invalid cloud connection")
    return section


def _save_remote(path: Path, provider: str, options: dict[str, str]) -> None:
    parser = configparser.ConfigParser(interpolation=None)
    parser[REMOTE] = {"type": provider, **options}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        parser.write(target)


def _account_path(root: Path, connection: str) -> Path:
    return root / f"{connection}.account.json"


def _account_details(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_bytes())
        if isinstance(value, dict) and isinstance(value.get("label"), str) and value["label"]:
            return value
    except (OSError, ValueError):
        pass
    return None


class CloudConnections:
    def __init__(self, state_dir: Path, *, owner_ref: str = ""):
        self.root = state_dir / "storage" / "cloud_connections"
        self.owner_ref = owner_ref

    def _google(self) -> GoogleDriveProvider:
        from adaos.services.agent_context import get_ctx

        return GoogleDriveProvider.from_context(get_ctx())

    def _yandex(self, *, authorization: bool = False) -> YandexDiskOAuth:
        from adaos.services.agent_context import get_ctx

        ctx = get_ctx()
        ingress = yandex_ingress(ctx) if authorization else None
        return YandexDiskOAuth.from_context(ctx, ingress=ingress)

    def _path(self, provider: str, connection_id: str) -> Path:
        if not _ID.fullmatch(connection_id):
            raise FileMountError("file_source_connection_invalid")
        return self.root / _provider(provider) / f"{connection_id}.conf"

    def accounts(self, provider: str) -> list[dict[str, str]]:
        root = self.root / _provider(provider)
        accounts = []
        if provider == "drive":
            for path in sorted(root.glob("*.account.json"))[:100]:
                account = _account_details(path)
                connection_id = path.name.removesuffix(".account.json")
                if account and _ID.fullmatch(connection_id) and account.get("owner_ref") == self.owner_ref:
                    accounts.append({"id": connection_id, "label": account["label"]})
            return sorted(accounts, key=lambda item: item["label"].casefold())
        identities: set[str] = set()
        if provider == "yandex":
            for path in sorted(root.glob("*.account.json"))[:100]:
                account = _account_details(path)
                connection_id = path.name.removesuffix(".account.json")
                if (account and account.get("authority") == "adaos" and account.get("canonical_id") == connection_id
                        and account.get("owner_ref") == self.owner_ref
                        and _ID.fullmatch(connection_id)):
                    identities.add(str(account.get("identity") or connection_id))
                    accounts.append({"id": connection_id, "label": account["label"]})
        for path in sorted(root.glob("*.conf"))[:100]:
            if not _ID.fullmatch(path.stem):
                continue
            meta_path = _account_path(root, path.stem)
            account = _account_details(meta_path)
            if account is None and provider == "yandex":
                try:
                    identity, label = yandex_disk_identity(json.loads(_read_connection(path)["token"])["access_token"])
                    account = {"identity": identity, "label": label}
                    atomic_write_json(meta_path, account)
                except (OSError, ValueError, KeyError, configparser.Error, YandexDiskOAuthError):
                    continue
            if not account or account.get("owner_ref", self.owner_ref) != self.owner_ref:
                continue
            identity = str(account.get("identity") or path.stem)
            if identity not in identities:
                identities.add(identity)
                accounts.append({"id": path.stem, "label": account["label"]})
        return sorted(accounts, key=lambda item: item["label"].casefold())

    def account_label(self, provider: str, connection_id: str) -> str:
        path = self._path(provider, connection_id)
        account = _account_details(_account_path(path.parent, connection_id))
        return account["label"] if account and account.get("owner_ref", self.owner_ref) == self.owner_ref else ""

    def adopt(self, provider: str, config: str) -> str:
        """Use a single existing OAuth login selected by the node owner."""
        if provider not in {"drive", "yandex"} or len(config.encode("utf-8")) > 65_536:
            raise FileMountError("file_source_existing_config_invalid")
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(config)
            candidates = [parser[name] for name in parser.sections() if parser[name].get("type") == provider]
            if len(candidates) != 1:
                raise ValueError("Exactly one provider connection is required")
            source = candidates[0]
            token = json.loads(source["token"])
            if not isinstance(token, dict) or not isinstance(token.get("access_token"), str) or not token["access_token"]:
                raise ValueError("No saved authorization")
            options = {key: source[key] for key in ("client_id", "client_secret") if key in source}
            if any(not _CLIENT_FIELD.fullmatch(value) for value in options.values()):
                raise ValueError("Invalid OAuth client")
            if provider == "drive":
                options["scope"] = "drive.readonly"
        except (configparser.Error, KeyError, TypeError, ValueError) as exc:
            raise FileMountError("file_source_existing_config_invalid") from exc
        connection_id = uuid4().hex
        _save_remote(self._path(provider, connection_id), provider, {**options, "token": json.dumps(token)})
        return connection_id

    def start(self, provider: str) -> dict[str, str]:
        _client_path()
        login_id = uuid4().hex
        if provider == "drive":
            result = self._google().begin_file_source_login(login_id, owner_ref=self.owner_ref)
            return {"connection_id": login_id, "url": result["authorization_url"]}
        if provider != "yandex":
            raise FileMountError("file_source_provider_invalid")
        try:
            url = self._yandex(authorization=True).begin_file_source_login(login_id)
        except IntegrationIngressError as exc:
            raise FileMountError("file_source_yandex_callback_unavailable") from exc
        return {"connection_id": login_id, "url": url}

    def status(self, provider: str, connection_id: str) -> dict:
        path = self._path(provider, connection_id)
        if provider == "drive" and not path.is_file():
            return self._google().file_source_login_status(connection_id, owner_ref=self.owner_ref)
        if provider == "yandex" and not path.is_file():
            return self._yandex().file_source_login_status(connection_id)
        if path.is_file():
            return {"status": "connected"}
        raise FileMountError("file_source_connection_unavailable")

    def cancel(self, provider: str, connection_id: str) -> None:
        self._path(provider, connection_id)
        if provider == "drive":
            self._google().cancel_file_source_login(connection_id, owner_ref=self.owner_ref)
            return
        if provider == "yandex":
            self._yandex().cancel_file_source_login(connection_id)

    def _managed_mount(self, provider: str, config: Path, connection_id: str) -> CloudFileMount:
        with _LOCK:
            if not config.is_file():
                _save_remote(config, provider, {"scope": "drive.readonly"} if provider == "drive" else {})
        return CloudFileMount(_client_path(), config, REMOTE, provider, (),
                              account_id=connection_id, owner_ref=self.owner_ref)

    def mount(self, provider: str, connection_id: str) -> CloudFileMount:
        config = self._path(provider, connection_id)
        account_path = _account_path(config.parent, connection_id)
        account = _account_details(account_path)
        managed = (provider == "drive" and account_path.is_file()
                   or provider == "yandex" and account and account.get("authority") == "adaos")
        if managed:
            if not account or account.get("owner_ref") != self.owner_ref:
                raise FileMountError("file_source_connection_unavailable")
            return self._managed_mount(provider, config, str(account.get("canonical_id", connection_id)))
        try:
            _read_connection(config)
        except (OSError, configparser.Error, KeyError, TypeError, ValueError) as exc:
            raise FileMountError("file_source_connection_unavailable") from exc
        return CloudFileMount(_client_path(), config, REMOTE, provider, ())

    def folders(self, provider: str, connection_id: str, relative: str, after: str | None) -> dict:
        return self.mount(provider, connection_id).list(relative, limit=MAX_DIRECTORY_PAGE, after=after, folders_only=True)

    def connect_webdav(self, *, url: str, username: str, password: str) -> dict[str, str]:
        try:
            address = urlsplit(url)
            if (address.scheme != "https" or not address.hostname or address.username is not None
                    or address.query or address.fragment or any(ord(char) < 33 for char in url)
                    or any(char in username + password for char in "\r\n\0")):
                raise ValueError("Invalid WebDAV address")
            port = address.port
        except ValueError as exc:
            raise FileMountError("file_source_webdav_address_invalid") from exc
        executable = _client_path()
        options = {"url": url, "user": username, "vendor": "other"}
        if password:
            try:
                result = subprocess.run([str(executable), "obscure", "-"], input=password.encode(),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=5, env=rclone_environment(),
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            except (OSError, subprocess.SubprocessError) as exc:
                raise FileMountError("file_source_webdav_connection_failed") from exc
            options["pass"] = result.stdout.decode("ascii").strip()
        connection_id = uuid4().hex
        path = self._path("webdav", connection_id)
        label = f"{username}@{address.hostname}" if username else address.hostname
        if port:
            label = f"{label}:{port}"
        _save_remote(path, "webdav", options)
        try:
            if self.mount("webdav", connection_id).stat("")["kind"] != "directory":
                raise FileMountError("file_mount_directory_required")
            atomic_write_json(_account_path(path.parent, connection_id), {"label": label})
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            raise
        return {"id": connection_id, "label": label}
