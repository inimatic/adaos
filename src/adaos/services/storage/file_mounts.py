"""Connect and resolve a scoped file source on its owning node."""

from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import heapq
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from typing import Iterator

from adaos.domain.distributed_runtime import PARTITION_READ_ID_PATTERN
from adaos.domain.node_identity import node_identity_token
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock


FILES_CAPABILITY = "capability:workspace.files.read"
MAX_DIRECTORY_PAGE = 100
MAX_READ_BYTES = 64 * 1024
MAX_DIRECTORY_SCAN = 20_000
MAX_RELATIVE_PATH = 1024
MAX_DEPTH = 32
_MOUNT_SCHEMA = "adaos.storage.local_file_mount.v1"


class FileMountError(ValueError):
    pass


def _mount_path(state_dir: Path, partition_id: str) -> Path:
    if not re.fullmatch(PARTITION_READ_ID_PATTERN, partition_id):
        raise FileMountError("file_mount_invalid_reference")
    key = hashlib.sha256(partition_id.encode()).hexdigest()
    return state_dir / "storage" / "file_mounts" / f"{key}.json"


def _scope(node_id: str, subnet_id: str) -> dict[str, str]:
    node = node_identity_token(node_id)
    if not node or not subnet_id:
        raise FileMountError("file_mount_node_identity_required")
    return {"node_id": node, "subnet_id": subnet_id}


def save_file_mount(state_dir: Path, partition_id: str, record: dict, *, node_id: str, subnet_id: str) -> dict[str, str]:
    path = _mount_path(state_dir, partition_id)
    scope = _scope(node_id, subnet_id)
    record = {**record, **scope, "partition_id": partition_id}
    with mutation_lock(path.with_suffix(".lock"), timeout_s=10):
        if path.is_file() and json.loads(path.read_text(encoding="utf-8")) != record:
            raise FileMountError("file_mount_already_connected")
        atomic_write_json(path, record)
    return {"resource_ref": f"partition:{partition_id}", **scope}


def _read_file_mount(state_dir: Path, partition_id: str, *, node_id: str, subnet_id: str) -> dict:
    path = _mount_path(state_dir, partition_id)
    scope = _scope(node_id, subnet_id)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["partition_id"] != partition_id or any(record[key] != value for key, value in scope.items()):
            raise ValueError("different mount owner")
        return record
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise FileMountError("file_mount_unavailable") from exc


def connect_local_mount(
    state_dir: Path, partition_id: str, root: Path, *, node_id: str, subnet_id: str,
) -> dict[str, str]:
    """Record an operator-selected directory in the node's private state."""
    if not root.is_absolute():
        raise FileMountError("file_mount_absolute_root_required")
    root = root.resolve(strict=True)
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise FileMountError("file_mount_directory_required")
    return save_file_mount(state_dir, partition_id, {
        "schema": _MOUNT_SCHEMA, "root": str(root), "device": info.st_dev, "inode": info.st_ino,
    }, node_id=node_id, subnet_id=subnet_id)


def _valid_name(name: str) -> bool:
    return (
        bool(name) and name not in {".", ".."} and len(name) <= 255
        and not any(char in '/\\:<>"|?*' or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in name)
        and not name.endswith((".", " ")) and not PureWindowsPath(name).is_reserved()
    )


def _parts(relative: str) -> tuple[str, ...]:
    if not isinstance(relative, str) or len(relative) > MAX_RELATIVE_PATH:
        raise FileMountError("file_mount_path_invalid")
    parts = tuple(relative.split("/")) if relative else ()
    if len(parts) > MAX_DEPTH or any(not _valid_name(part) for part in parts):
        raise FileMountError("file_mount_path_invalid")
    return parts


@lru_cache(maxsize=1)
def _windows_api():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    final = kernel.GetFinalPathNameByHandleW
    final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final.restype = wintypes.DWORD
    attributes = kernel.GetFileInformationByHandleEx
    attributes.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    attributes.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    return create, final, attributes, close


@contextmanager
def _open_windows(path: Path) -> Iterator[tuple[int | None, os.stat_result]]:
    import ctypes
    import msvcrt

    create, final, attributes, close = _windows_api()
    # Pin directories against removal and inspect the opened object itself.
    handle = create(str(path), 0x80000000, 3, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        tags = (ctypes.c_ulong * 2)()
        buffer = ctypes.create_unicode_buffer(32768)
        length = final(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer) or not attributes(handle, 9, tags, ctypes.sizeof(tags)):
            raise FileMountError("file_mount_entry_unavailable")
        physical = buffer.value
        if physical.startswith("\\\\?\\UNC\\"):
            physical = "\\\\" + physical[8:]
        elif physical.startswith("\\\\?\\"):
            physical = physical[4:]
        if Path(physical) != path or tags[0] & 0x400:
            raise FileMountError("file_mount_link_disallowed")
        if tags[0] & 0x10:
            yield None, path.stat()
            return
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        handle = None
        try:
            yield fd, os.fstat(fd)
        finally:
            os.close(fd)
    finally:
        if handle is not None:
            close(handle)


@dataclass(frozen=True, slots=True)
class LocalFileMount:
    root: Path
    device: int
    inode: int

    @classmethod
    def load(cls, state_dir: Path, partition_id: str, *, node_id: str, subnet_id: str) -> LocalFileMount:
        return cls.from_record(_read_file_mount(state_dir, partition_id, node_id=node_id, subnet_id=subnet_id))

    @classmethod
    def from_record(cls, record: dict) -> LocalFileMount:
        try:
            if record["schema"] != _MOUNT_SCHEMA:
                raise ValueError("different mount backend")
            root = Path(record["root"])
            if not root.is_absolute():
                raise ValueError("non-absolute mount root")
            return cls(root, int(record["device"]), int(record["inode"]))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise FileMountError("file_mount_unavailable") from exc

    def _verify_root(self, info: os.stat_result) -> None:
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (self.device, self.inode):
            raise FileMountError("file_mount_root_changed")

    @contextmanager
    def _open(self, parts: tuple[str, ...]) -> Iterator[tuple[int | None, Path, os.stat_result]]:
        try:
            with ExitStack() as stack:
                path = self.root
                if os.name == "nt":
                    fd, info = stack.enter_context(_open_windows(path))
                    self._verify_root(info)
                    for part in parts:
                        if fd is not None:
                            raise FileMountError("file_mount_directory_required")
                        path = path / part
                        fd, info = stack.enter_context(_open_windows(path))
                        if info.st_dev != self.device:
                            raise FileMountError("file_mount_entry_unsupported")
                else:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    fd = os.open(path, flags | os.O_DIRECTORY)
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    self._verify_root(info)
                    for index, part in enumerate(parts):
                        child_flags = flags | (os.O_DIRECTORY if index < len(parts) - 1 else 0)
                        fd = os.open(part, child_flags, dir_fd=fd)
                        stack.callback(os.close, fd)
                        info = os.fstat(fd)
                        if info.st_dev != self.device:
                            raise FileMountError("file_mount_entry_unsupported")
                        path = path / part
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise FileMountError("file_mount_entry_unsupported")
                yield fd, path, info
        except OSError as exc:
            raise FileMountError("file_mount_entry_unavailable") from exc

    def stat(self, relative: str) -> dict:
        parts = _parts(relative)
        with self._open(parts) as (_, _, info):
            return _entry(parts, info)

    def list(self, relative: str, *, limit: int, after: str | None) -> dict:
        parts = _parts(relative)
        if type(limit) is not int or not 1 <= limit <= MAX_DIRECTORY_PAGE:
            raise FileMountError("file_mount_page_limit")
        if after is not None and (not isinstance(after, str) or not _valid_name(after)):
            raise FileMountError("file_mount_cursor_invalid")
        with self._open(parts) as (fd, path, info):
            if not stat.S_ISDIR(info.st_mode):
                raise FileMountError("file_mount_directory_required")
            with os.scandir(path if os.name == "nt" else fd) as entries:
                page = heapq.nsmallest(limit + 1, self._entries(entries, parts, after), key=lambda row: row["name"])
        return {"items": page[:limit], "next_after": page[limit - 1]["name"] if len(page) > limit else None}

    def _entries(self, entries, parts: tuple[str, ...], after: str | None) -> Iterator[dict]:
        if len(parts) == MAX_DEPTH:
            return
        parent_length = sum(map(len, parts)) + len(parts)
        for index, entry in enumerate(entries):
            if index >= MAX_DIRECTORY_SCAN:
                raise FileMountError("file_mount_directory_scan_limit")
            if (not _valid_name(entry.name) or parent_length + len(entry.name) > MAX_RELATIVE_PATH
                    or (after is not None and entry.name <= after)):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            # Windows directory results omit st_dev. Reparse entries are
            # omitted here and actual reads also verify the opened volume.
            if ((os.name == "nt" or info.st_dev == self.device) and not getattr(info, "st_file_attributes", 0) & 0x400
                    and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
                yield _entry((*parts, entry.name), info)

    def read(self, relative: str, *, offset: int, limit: int) -> dict:
        parts = _parts(relative)
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= MAX_READ_BYTES:
            raise FileMountError("file_mount_read_range_invalid")
        with self._open(parts) as (fd, _, info):
            if fd is None or not stat.S_ISREG(info.st_mode):
                raise FileMountError("file_mount_regular_file_required")
            os.lseek(fd, offset, os.SEEK_SET)
            data = os.read(fd, limit)
            finished = os.fstat(fd)
            if (info.st_mtime_ns, info.st_size) != (finished.st_mtime_ns, finished.st_size):
                raise FileMountError("file_mount_file_changed")
        next_offset = offset + len(data)
        return {"entry": _entry(parts, info), "offset": offset, "next_offset": next_offset,
                "eof": next_offset >= info.st_size, "data_base64": base64.b64encode(data).decode("ascii")}


def _entry(parts: tuple[str, ...], info: os.stat_result) -> dict:
    directory = stat.S_ISDIR(info.st_mode)
    return {"name": parts[-1] if parts else "", "relative": "/".join(parts),
            "kind": "directory" if directory else "file", "size": None if directory else info.st_size,
            "modified_ns": info.st_mtime_ns}


def load_file_mount(state_dir: Path, partition_id: str, *, node_id: str, subnet_id: str):
    record = _read_file_mount(state_dir, partition_id, node_id=node_id, subnet_id=subnet_id)
    if record.get("schema") == _MOUNT_SCHEMA:
        return LocalFileMount.from_record(record)
    from .cloud_file_mounts import CloudFileMount

    return CloudFileMount.from_record(record)
