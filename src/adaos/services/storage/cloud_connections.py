"""Manage node-owned cloud logins and browse folders before publishing a source."""

from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import RLock, Thread, Timer
from uuid import uuid4

from .cloud_file_mounts import CloudFileMount
from .file_mounts import FileMountError, MAX_DIRECTORY_PAGE


BACKENDS = frozenset({"drive", "yandex"})
REMOTE = "adaos"
_AUTH_LINK = re.compile(rb"http://127\.0\.0\.1:53682/auth\?state=[a-zA-Z0-9_-]{16,512}(?![a-zA-Z0-9_-])")
_ID = re.compile(r"[a-f0-9]{32}")
_CLIENT_FIELD = re.compile(r"[a-zA-Z0-9._-]{1,256}")
_GOOGLE_CLIENT_FILE = "ADAOS_GOOGLE_DRIVE_OAUTH_CLIENT_FILE"
_MAX_CLIENT_FILE_BYTES = 16_384
_LOCK = RLock()
_MAX_LOGIN_SECONDS = 300


@dataclass(slots=True)
class _Login:
    process: subprocess.Popen
    provider: str
    path: Path
    status: str = "waiting"
    url: str | None = field(default=None, repr=False)
    reason: str | None = None


_logins: dict[str, _Login] = {}


def _client_path() -> Path:
    executable = shutil.which("rclone")
    if not executable:
        raise FileMountError("file_mount_cloud_client_unavailable")
    return Path(executable).resolve(strict=True)


def _provider(provider: str) -> str:
    if provider not in BACKENDS:
        raise FileMountError("file_source_provider_invalid")
    return provider


def _google_client_options(client_id: object, client_secret: object) -> dict[str, str]:
    if not (isinstance(client_id, str) and _CLIENT_FIELD.fullmatch(client_id)
            and client_id.endswith(".apps.googleusercontent.com")
            and isinstance(client_secret, str) and _CLIENT_FIELD.fullmatch(client_secret)):
        raise FileMountError("file_source_google_client_required")
    return {"client_id": client_id, "client_secret": client_secret, "scope": "drive.readonly"}


def _node_google_client() -> dict[str, str] | None:
    filename = os.environ.get(_GOOGLE_CLIENT_FILE)
    if not filename:
        return None
    try:
        path = Path(filename)
        if not path.is_file():
            return None
        with path.open("rb") as source:
            raw = source.read(_MAX_CLIENT_FILE_BYTES + 1)
        if len(raw) > _MAX_CLIENT_FILE_BYTES:
            return None
        document = json.loads(raw)
        client = document.get("installed") if isinstance(document, dict) else None
        if isinstance(client, dict):
            return _google_client_options(client.get("client_id"), client.get("client_secret"))
    except (OSError, ValueError):
        return None
    return None


def _read_connection(path: Path) -> configparser.SectionProxy:
    parser = configparser.ConfigParser(interpolation=None)
    with path.open(encoding="utf-8") as source:
        parser.read_file(source)
    section = parser[REMOTE]
    if section["type"] != path.parent.name or not json.loads(section["token"]).get("access_token"):
        raise ValueError("Invalid cloud connection")
    return section


def _save_connection(path: Path, provider: str, token: dict, options: dict[str, str]) -> None:
    parser = configparser.ConfigParser(interpolation=None)
    parser[REMOTE] = {"type": provider, **options, "token": json.dumps(token, separators=(",", ":"))}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as target:
        parser.write(target)


class CloudConnections:
    def __init__(self, state_dir: Path):
        self.root = state_dir / "storage" / "cloud_connections"

    def google_client_configured(self) -> bool:
        return _node_google_client() is not None

    def _path(self, provider: str, connection_id: str) -> Path:
        if not _ID.fullmatch(connection_id):
            raise FileMountError("file_source_connection_invalid")
        return self.root / _provider(provider) / f"{connection_id}.conf"

    def list(self) -> dict[str, list[str]]:
        connections: dict[str, list[str]] = {}
        for provider in sorted(BACKENDS):
            ready = []
            for path in sorted((self.root / provider).glob("*.conf"), key=lambda item: item.name):
                try:
                    _read_connection(path)
                except (OSError, configparser.Error, KeyError, TypeError, ValueError):
                    continue
                ready.append(path.stem)
            connections[provider] = ready
        return connections

    def adopt(self, provider: str, config: str) -> str:
        """Use a single existing OAuth login selected by the node owner."""
        _provider(provider)
        if len(config.encode("utf-8")) > 65_536:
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
        _save_connection(self._path(provider, connection_id), provider, token, options)
        return connection_id

    def start(self, provider: str, *, client_id: str | None, client_secret: str | None) -> str:
        _provider(provider)
        options: dict[str, str] = {}
        if provider == "drive":
            configured = _node_google_client() if client_id is None and client_secret is None else None
            options = configured or _google_client_options(client_id, client_secret)
        executable = _client_path()
        connection_id = uuid4().hex
        path = self._path(provider, connection_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        environment = {key: value for key, value in os.environ.items()
                       if key != _GOOGLE_CLIENT_FILE and not key.upper().startswith("RCLONE_")}
        environment.update({f"RCLONE_DRIVE_{key.upper()}": value for key, value in options.items()})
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
            login = _Login(process=process, provider=provider, path=path)
            _logins[connection_id] = login
            Thread(target=_complete_login, args=(login, options), daemon=True, name="file-source-oauth").start()
        return connection_id

    def status(self, provider: str, connection_id: str) -> dict:
        path = self._path(provider, connection_id)
        with _LOCK:
            login = _logins.get(connection_id)
            if login is not None and login.path == path:
                return {"status": login.status, "url": login.url, "reason": login.reason}
        if path.is_file():
            return {"status": "connected"}
        raise FileMountError("file_source_connection_unavailable")

    def cancel(self, provider: str, connection_id: str) -> None:
        path = self._path(provider, connection_id)
        with _LOCK:
            login = _logins.get(connection_id)
            if login is not None and login.path == path and login.status == "waiting":
                login.status = "cancelled"
                login.url = None
                login.process.kill()

    def mount(self, provider: str, connection_id: str) -> CloudFileMount:
        config = self._path(provider, connection_id)
        try:
            _read_connection(config)
        except (OSError, configparser.Error, KeyError, TypeError, ValueError) as exc:
            raise FileMountError("file_source_connection_unavailable") from exc
        return CloudFileMount(_client_path(), config, REMOTE, provider, ())

    def folders(self, provider: str, connection_id: str, relative: str, after: str | None) -> dict:
        return self.mount(provider, connection_id).list(relative, limit=MAX_DIRECTORY_PAGE, after=after, folders_only=True)


def _complete_login(login: _Login, options: dict[str, str]) -> None:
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
        with _LOCK:
            if login.status == "waiting":
                _save_connection(login.path, login.provider, token, options)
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
