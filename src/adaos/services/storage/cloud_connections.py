"""Manage node-owned cloud logins and browse folders before publishing a source."""

from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import RLock, Thread, Timer
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.providers.google_drive import GoogleDriveProvider

from .cloud_file_mounts import CloudFileMount, rclone_environment
from .file_mounts import FileMountError, MAX_DIRECTORY_PAGE
from .file_source_providers import CLOUD_PROVIDERS


REMOTE = "adaos"
_AUTH_LINK = re.compile(rb"http://127\.0\.0\.1:53682/auth\?state=[a-zA-Z0-9_-]{16,512}(?![a-zA-Z0-9_-])")
_ID = re.compile(r"[a-f0-9]{32}")
_CLIENT_FIELD = re.compile(r"[a-zA-Z0-9._-]{1,256}")
_LOCK = RLock()
_MAX_LOGIN_SECONDS = 300


@dataclass(slots=True)
class _Login:
    process: subprocess.Popen
    path: Path
    status: str = "waiting"
    url: str | None = field(default=None, repr=False)
    reason: str | None = None
    account: dict[str, str] | None = None


_logins: dict[str, _Login] = {}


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


def _save_remote(path: Path, provider: str, options: dict[str, str], *, replace: bool = False) -> None:
    parser = configparser.ConfigParser(interpolation=None)
    parser[REMOTE] = {"type": provider, **options}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = path.with_suffix(f".{uuid4().hex}.pending") if replace else path
    try:
        descriptor = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            parser.write(target)
        if replace:
            os.replace(dest, path)
    finally:
        if replace:
            dest.unlink(missing_ok=True)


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


def _yandex_identity(token: dict) -> tuple[str, str]:
    try:
        with requests.get("https://cloud-api.yandex.net/v1/disk", params={"fields": "user"},
                          headers={"Authorization": f"OAuth {token['access_token']}"},
                          timeout=(4, 8), allow_redirects=False) as response:
            if response.status_code != 200 or len(response.content) > 256 * 1024:
                raise ValueError("Account information unavailable")
            user = response.json().get("user") or {}
            label = str(user.get("login") or "").strip()
            identity = str(user.get("uid") or label.casefold()).strip()
            if not label or not identity or len(identity) > 256 or len(label) > 128:
                raise ValueError("Account identity unavailable")
            return identity, label
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        raise FileMountError("file_source_account_unavailable") from exc


class CloudConnections:
    def __init__(self, state_dir: Path, *, owner_ref: str = ""):
        self.root = state_dir / "storage" / "cloud_connections"
        self.owner_ref = owner_ref

    def _google(self) -> GoogleDriveProvider:
        from adaos.services.agent_context import get_ctx

        return GoogleDriveProvider.from_context(get_ctx())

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
        for path in sorted(root.glob("*.conf"))[:100]:
            if not _ID.fullmatch(path.stem):
                continue
            meta_path = _account_path(root, path.stem)
            account = _account_details(meta_path)
            if account is None and provider == "yandex":
                try:
                    identity, label = _yandex_identity(json.loads(_read_connection(path)["token"]))
                    account = {"identity": identity, "label": label}
                    atomic_write_json(meta_path, account)
                except (OSError, ValueError, KeyError, configparser.Error):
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
        executable = _client_path()
        login_id = uuid4().hex
        if provider == "drive":
            result = self._google().begin_file_source_login(login_id, owner_ref=self.owner_ref)
            return {"connection_id": login_id, "url": result["authorization_url"]}
        if provider != "yandex":
            raise FileMountError("file_source_provider_invalid")
        path = self._path(provider, login_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        environment = rclone_environment()
        environment["RCLONE_YANDEX_AUTH_URL"] = "https://oauth.yandex.com/authorize?force_confirm=yes"
        with _LOCK:
            if any(login.status == "waiting" for login in _logins.values()):
                raise FileMountError("file_source_authorization_in_progress")
            try:
                process = subprocess.Popen(
                    [str(executable), "authorize", provider, "--auth-no-open-browser", "--config", str(path)],
                    cwd=path.parent, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except OSError as exc:
                raise FileMountError("file_mount_cloud_client_unavailable") from exc
            _logins.clear()
            login = _Login(process=process, path=path)
            _logins[login_id] = login
            Thread(target=_complete_login, args=(login,), daemon=True, name="file-source-oauth").start()
        return {"connection_id": login_id}

    def status(self, provider: str, connection_id: str) -> dict:
        path = self._path(provider, connection_id)
        if provider == "drive" and not path.is_file():
            return self._google().file_source_login_status(connection_id, owner_ref=self.owner_ref)
        with _LOCK:
            login = _logins.get(connection_id)
            if login is not None and login.path == path:
                return {"status": login.status, "url": login.url, "reason": login.reason, **(login.account or {})}
        if path.is_file():
            return {"status": "connected"}
        raise FileMountError("file_source_connection_unavailable")

    def cancel(self, provider: str, connection_id: str) -> None:
        path = self._path(provider, connection_id)
        if provider == "drive":
            self._google().cancel_file_source_login(connection_id, owner_ref=self.owner_ref)
            return
        with _LOCK:
            login = _logins.get(connection_id)
            if login is not None and login.path == path and login.status == "waiting":
                login.status = "cancelled"
                login.url = None
                login.process.kill()

    def _google_remote(self, connection_id: str) -> Path:
        config = self._path("drive", connection_id)
        account = _account_details(_account_path(config.parent, connection_id))
        if account is None or account.get("owner_ref") != self.owner_ref:
            raise FileMountError("file_source_connection_unavailable")
        with _LOCK:
            if not config.is_file():
                _save_remote(config, "drive", {"scope": "drive.readonly"})
        return config

    def mount(self, provider: str, connection_id: str) -> CloudFileMount:
        config = self._path(provider, connection_id)
        if provider == "drive" and _account_path(config.parent, connection_id).is_file():
            return CloudFileMount(_client_path(), self._google_remote(connection_id), REMOTE, provider, (),
                                  account_id=connection_id, owner_ref=self.owner_ref)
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


def _complete_login(login: _Login) -> None:
    process = login.process
    deadline = Timer(_MAX_LOGIN_SECONDS, process.kill)
    deadline.daemon = True
    deadline.start()
    token = None
    try:
        with process.stdout as stream:
            for _ in range(256):
                line = stream.readline(16_384)
                if not line:
                    break
                if match := _AUTH_LINK.search(line):
                    with _LOCK:
                        if login.status == "waiting":
                            login.url = match.group().decode("ascii")
                if line.strip() == b"Paste the following into your remote machine --->":
                    token = json.loads(stream.readline(16_384))
                    if not isinstance(token, dict) or not isinstance(token.get("access_token"), str) or not token["access_token"]:
                        raise ValueError("Missing OAuth token")
            else:
                raise ValueError("OAuth output limit reached")
        if process.wait() or token is None:
            raise ValueError("OAuth did not complete")
        identity, label = _yandex_identity(token)
        root = login.path.parent
        with _LOCK:
            if login.status == "waiting":
                existing_ids = []
                for path in sorted(root.glob("*.account.json")):
                    details = _account_details(path)
                    connection_id = path.name.removesuffix(".account.json")
                    if details and details.get("identity") == identity and _ID.fullmatch(connection_id):
                        existing_ids.append(connection_id)
                connection_ids = existing_ids or [hashlib.sha256(f"yandex\0{identity}".encode()).hexdigest()[:32]]
                # Previously published folders can refer to any legacy connection for this account.
                for connection_id in connection_ids:
                    config = root / f"{connection_id}.conf"
                    _save_remote(config, "yandex", {"token": json.dumps(token)}, replace=config.is_file())
                    atomic_write_json(_account_path(root, connection_id), {"identity": identity, "label": label})
                login.account = {"connection_id": connection_ids[0], "label": label}
                login.status = "connected"
    except (OSError, TypeError, ValueError):
        with _LOCK:
            if login.status == "waiting":
                login.status = "failed"
                login.reason = "file_source_authorization_failed"
    finally:
        deadline.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()
        with _LOCK:
            login.url = None
