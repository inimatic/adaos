"""Use a node-owned rclone connection as a scoped file source."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import heapq
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Timer

from .file_mounts import (
    MAX_DEPTH, MAX_DIRECTORY_PAGE, MAX_DIRECTORY_SCAN, MAX_READ_BYTES, MAX_RELATIVE_PATH,
    FileMountError, _parts, _valid_name, save_file_mount,
)
from .file_source_providers import CLOUD_PROVIDERS, file_source_owner_ref


_SCHEMA = "adaos.storage.cloud_file_mount.v1"
_REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_METADATA_BYTES = 8 * 1024 * 1024
_OPERATION_SECONDS = 20
_PROCESS_ENV_KEYS = {
    "APPDATA", "HOME", "LANG", "LC_ALL", "LOCALAPPDATA", "PATH", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP",
    "USERPROFILE", "WINDIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "XDG_CACHE_HOME",
}


def rclone_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() in _PROCESS_ENV_KEYS}


def _rclone(executable: Path, config: Path, args: list[str], maximum: int, *,
            credential_environment: dict[str, str] | None = None) -> bytes:
    environment = rclone_environment()
    environment.update(credential_environment or {})
    try:
        process = subprocess.Popen(
            [str(executable), "--config", str(config), "--retries", "1", "--low-level-retries", "1",
             "--contimeout", "5s", "--timeout", "15s", *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            cwd=config.parent, env=environment,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError as exc:
        raise FileMountError("file_mount_cloud_client_unavailable") from exc
    deadline = Timer(_OPERATION_SECONDS, process.kill)
    deadline.daemon = True
    deadline.start()
    try:
        with process.stdout as stdout:
            data = stdout.read(maximum + 1)
            if len(data) > maximum:
                raise FileMountError("file_mount_cloud_result_limit")
        status = process.wait()
        if status in {3, 4}:
            raise FileMountError("file_mount_entry_unavailable")
        if status:
            raise FileMountError("file_mount_cloud_unavailable")
        return data
    finally:
        deadline.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()


@dataclass(frozen=True, slots=True)
class CloudFileMount:
    executable: Path
    config: Path
    remote: str
    backend: str
    root: tuple[str, ...]
    root_id: str | None = None
    account_id: str | None = None
    owner_ref: str | None = None

    @classmethod
    def from_record(cls, record: dict) -> CloudFileMount:
        try:
            executable = Path(record["executable"])
            config = Path(record["config"])
            remote, backend = record["remote"], record["backend"]
            root_id = record.get("root_id")
            account_id, owner_ref = record.get("account_id"), record.get("owner_ref")
            if (record.get("schema") != _SCHEMA or not executable.is_absolute() or not config.is_absolute()
                    or not _REMOTE.fullmatch(remote) or backend not in CLOUD_PROVIDERS
                    or account_id is not None and (backend not in {"drive", "yandex"} or not isinstance(account_id, str)
                        or not re.fullmatch(r"[a-f0-9]{32}", account_id) or not isinstance(owner_ref, str)
                        or not owner_ref.startswith("service:file-sources:"))
                    or root_id is not None and (backend != "drive" or not isinstance(root_id, str)
                                                or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", root_id))):
                raise ValueError("invalid cloud mount")
            return cls(executable, config, remote, backend, _parts(record["root"]), root_id, account_id, owner_ref)
        except (KeyError, TypeError, ValueError) as exc:
            raise FileMountError("file_mount_unavailable") from exc

    def _address(self, parts: tuple[str, ...]) -> str:
        return f"{self.remote}:{'/'.join(parts if self.root_id else (*self.root, *parts))}"

    def _scope(self, args: list[str]) -> list[str]:
        # A shortcut could otherwise expose a file outside the selected folder.
        if self.backend != "drive":
            return args
        drive_args = [*args, "--drive-skip-shortcuts"]
        if self.root_id:
            drive_args.extend(("--drive-root-folder-id", self.root_id))
        return drive_args

    def _run(self, args: list[str], maximum: int) -> bytes:
        account_id, owner_ref = self.account_id, self.owner_ref
        if self.backend == "yandex" and account_id is None:
            # Existing mount records retain their original config locator after a Root OAuth reconnection.
            from adaos.services.providers.yandex_disk import yandex_account_record

            account = yandex_account_record(self.config.with_suffix(".account.json"))
            if account.get("authority") == "adaos":
                account_id, owner_ref = account.get("canonical_id"), account.get("owner_ref")
                if not isinstance(account_id, str) or not re.fullmatch(r"[a-f0-9]{32}", account_id):
                    raise FileMountError("file_mount_cloud_connection_unavailable")
        if account_id is None:
            return _rclone(self.executable, self.config, args, maximum)
        from adaos.services.agent_context import get_ctx
        from adaos.services.providers.google_drive import GoogleDriveProvider
        from adaos.services.providers.google_gmail import GoogleGmailProviderError
        from adaos.services.providers.yandex_disk import YandexDiskOAuth, YandexDiskOAuthError

        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        if owner_ref != file_source_owner_ref(owner.config.node_id):
            raise FileMountError("file_mount_cloud_connection_unavailable")
        try:
            if self.backend == "yandex":
                token = YandexDiskOAuth.from_context(owner).file_source_token(account_id)
            else:
                token = GoogleDriveProvider.from_context(owner).file_source_token(account_id, owner_ref=owner_ref)
        except YandexDiskOAuthError as exc:
            raise FileMountError("file_source_yandex_reconnect_required") from exc
        except GoogleGmailProviderError as exc:
            raise FileMountError("file_source_google_reconnect_required") from exc
        return _rclone(self.executable, self.config, args, maximum,
                       credential_environment={f"RCLONE_CONFIG_{self.remote.upper()}_TOKEN": token})

    def _json(self, args: list[str]):
        try:
            return json.loads(self._run(args, _METADATA_BYTES))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise FileMountError("file_mount_cloud_result_invalid") from exc

    def _stat(self, parts: tuple[str, ...]) -> dict:
        row = self._json([
            *self._scope(["lsjson", "--stat", "--no-mimetype"]), "--", self._address(parts),
        ])
        if not isinstance(row, dict):
            raise FileMountError("file_mount_cloud_result_invalid")
        return row

    def stat(self, relative: str) -> dict:
        parts = _parts(relative)
        return _entry(self._stat(parts), parts)

    def list(self, relative: str, *, limit: int, after: str | None, folders_only: bool = False) -> dict:
        parts = _parts(relative)
        if type(limit) is not int or not 1 <= limit <= MAX_DIRECTORY_PAGE:
            raise FileMountError("file_mount_page_limit")
        if after is not None and (not isinstance(after, str) or not _valid_name(after)):
            raise FileMountError("file_mount_cursor_invalid")
        if not self._stat(parts).get("IsDir"):
            raise FileMountError("file_mount_directory_required")
        args = ["lsjson", "--max-depth", "1", "--no-mimetype"]
        if folders_only:
            args.append("--dirs-only")
        rows = self._json([*self._scope(args), "--", self._address(parts)])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise FileMountError("file_mount_cloud_result_invalid")
        if len(rows) > MAX_DIRECTORY_SCAN:
            raise FileMountError("file_mount_directory_scan_limit")
        entries = {}
        if len(parts) < MAX_DEPTH:
            for row in rows:
                name = row.get("Name")
                if (folders_only and row.get("IsDir") is not True or not isinstance(name, str) or not _valid_name(name)
                        or len("/".join((*parts, name))) > MAX_RELATIVE_PATH or after is not None and name <= after):
                    continue
                if name in entries:
                    raise FileMountError("file_mount_cloud_ambiguous_entry")
                entries[name] = _entry(row, (*parts, name))
        page = heapq.nsmallest(limit + 1, entries)
        return {"items": [entries[name] for name in page[:limit]],
                "next_after": page[limit - 1] if len(page) > limit else None}

    def read(self, relative: str, *, offset: int, limit: int) -> dict:
        parts = _parts(relative)
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= MAX_READ_BYTES:
            raise FileMountError("file_mount_read_range_invalid")
        before = self._stat(parts)
        entry = _entry(before, parts)
        size = entry["size"]
        if size is None or size < 0:
            raise FileMountError("file_mount_regular_file_required")
        data = b""
        if offset < size:
            data = self._run([
                *self._scope(["cat", "--offset", str(offset), "--count", str(limit)]), "--", self._address(parts),
            ], limit)
            after = self._stat(parts)
            if any(before.get(key) != after.get(key) for key in ("ID", "ModTime", "Size", "IsDir")):
                raise FileMountError("file_mount_file_changed")
        next_offset = offset + len(data)
        return {"entry": entry, "offset": offset, "next_offset": next_offset, "eof": next_offset >= size,
                "data_base64": base64.b64encode(data).decode("ascii")}


def _entry(row: dict, parts: tuple[str, ...]) -> dict:
    try:
        is_dir = row["IsDir"]
        size = None if is_dir else int(row["Size"])
        modified_ns = int(datetime.fromisoformat(row["ModTime"]).timestamp() * 1_000_000_000) if row.get("ModTime") else 0
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise FileMountError("file_mount_cloud_result_invalid") from exc
    return {"name": parts[-1] if parts else "", "relative": "/".join(parts),
            "kind": "directory" if is_dir else "file", "size": size, "modified_ns": modified_ns}


def connect_cloud_mount(
    state_dir: Path, partition_id: str, *, config: Path, remote: str, backend: str, root: str,
    node_id: str, subnet_id: str, account_id: str | None = None,
) -> dict[str, str]:
    """Verify an operator-selected cloud folder before recording its private locator."""
    executable = shutil.which("rclone")
    if not executable:
        raise FileMountError("file_mount_cloud_client_unavailable")
    record = {"schema": _SCHEMA, "config": str(config.resolve(strict=True)), "remote": remote,
              "backend": backend, "root": root, "executable": str(Path(executable).resolve(strict=True))}
    if account_id is not None:
        record.update(account_id=account_id, owner_ref=file_source_owner_ref(node_id))
    mount = CloudFileMount.from_record(record)
    remotes = mount._json(["listremotes", "--json", "--exact", "--name", mount.remote])
    if (not isinstance(remotes, list) or len(remotes) != 1 or not isinstance(remotes[0], dict)
            or remotes[0].get("type") != backend or remotes[0].get("source") != "file"):
        raise FileMountError("file_mount_cloud_connection_unavailable")
    directory = mount._stat(())
    if not directory.get("IsDir"):
        raise FileMountError("file_mount_directory_required")
    if backend == "drive" and root:
        record["root_id"] = directory.get("ID")
        if not record["root_id"]:
            raise FileMountError("file_mount_cloud_folder_identity_unavailable")
        CloudFileMount.from_record(record)
    return save_file_mount(state_dir, partition_id, record, node_id=node_id, subnet_id=subnet_id)
