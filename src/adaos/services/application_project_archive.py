"""Portable snapshots of one application-owned project."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping, Protocol
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from adaos.services.storage.upload_context import MAX_STREAMED_TOOL_ATTACHMENT_BYTES


ARCHIVE_SCHEMA = "adaos.application.project_archive.v1"
ARCHIVE_SUFFIX = ".adaosproj"
ARCHIVE_MEDIA_TYPE = "application/vnd.adaos.project+zip"
DECLARATION_SCHEMA = "adaos.skill.project_archives.v1"
MAX_ARCHIVE_BYTES = MAX_STREAMED_TOOL_ATTACHMENT_BYTES
_MAX_PROJECT_BYTES = 64 * 1024 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_ASSETS = 1024
_CHUNK_BYTES = 1024 * 1024
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class ProjectArchiveError(ValueError):
    """The archive cannot be exported or restored under the requested contract."""


@dataclass(frozen=True, slots=True)
class ProjectSnapshot:
    project_id: str
    revision: str
    data: Mapping[str, Any]
    assets: Mapping[str, Path]


@dataclass(frozen=True, slots=True)
class PreparedProject:
    snapshot_id: str
    data_version: int
    source_subnet_ref: str | None
    snapshot: ProjectSnapshot


@dataclass(frozen=True, slots=True)
class ProjectImport:
    project_id: str
    created: bool


class ProjectArchiveAdapter(Protocol):
    project_type: str
    data_version: int
    readable_versions: tuple[int, ...]

    def capture(self, project_id: str) -> ProjectSnapshot: ...

    def restore(self, project: PreparedProject) -> ProjectImport: ...


def declared_project_archives(manifest: Mapping[str, Any]) -> dict[str, tuple[int, tuple[int, ...]]]:
    raw = manifest.get("project_archives")
    if raw is None:
        return {}
    if (not isinstance(raw, dict) or set(raw) != {"schema", "types"} or raw["schema"] != DECLARATION_SCHEMA
            or not isinstance(raw["types"], list) or not 1 <= len(raw["types"]) <= 16):
        raise ProjectArchiveError("Invalid skill project_archives declaration")
    result = {}
    for item in raw["types"]:
        if not isinstance(item, dict) or set(item) != {"project_type", "data_version", "readable_versions"}:
            raise ProjectArchiveError("Invalid skill project archive type declaration")
        name = _token(item["project_type"], "type")
        data_version = item["data_version"]
        readable = item["readable_versions"]
        if (type(data_version) is not int or data_version < 1 or not isinstance(readable, list)
                or not 1 <= len(readable) <= 16 or any(type(value) is not int or value < 1 for value in readable)
                or len(set(readable)) != len(readable) or data_version not in readable or name in result):
            raise ProjectArchiveError("Invalid or repeated project archive data version")
        result[name] = (data_version, tuple(readable))
    return result


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ProjectArchiveError(f"Invalid project archive {field}")
    return value


def _revision(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(ord(char) < 32 for char in value):
        raise ProjectArchiveError("Invalid project archive revision")
    return value


def _subnet_ref(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith("subnet:"):
        raise ProjectArchiveError("Invalid project archive source subnet")
    _token(value[7:], "source subnet")
    return value


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _json_bytes(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProjectArchiveError("Project archive metadata must be JSON") from exc


def _json_dict(data: bytes) -> dict:
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ProjectArchiveError("Project archive JSON contains repeated fields")
        return result

    def invalid_number(_):
        raise ProjectArchiveError("Project archive JSON contains a non-finite number")

    value = json.loads(data, object_pairs_hook=unique_fields, parse_constant=invalid_number)
    if not isinstance(value, dict):
        raise ProjectArchiveError("Project archive metadata must be a JSON object")
    return value


def _copy(source: BinaryIO, destination: BinaryIO, size_bytes: int) -> str:
    digest = hashlib.sha256()
    remaining = size_bytes
    while remaining:
        block = source.read(min(_CHUNK_BYTES, remaining))
        if not block:
            raise ProjectArchiveError("Project archive file changed or is truncated")
        destination.write(block)
        digest.update(block)
        remaining -= len(block)
    if source.read(1):
        raise ProjectArchiveError("Project archive file exceeds its declared size")
    return "sha256:" + digest.hexdigest()


def write_project_archive(
    destination: BinaryIO,
    snapshot: ProjectSnapshot,
    *,
    project_type: str,
    data_version: int,
    source_subnet_ref: str | None = None,
) -> str:
    if type(data_version) is not int or data_version < 1:
        raise ProjectArchiveError("Invalid project archive data version")
    manifest = {
        "schema": ARCHIVE_SCHEMA,
        "project_type": _token(project_type, "type"),
        "data_version": data_version,
        "project_id": _token(snapshot.project_id, "project id"),
        "revision": _revision(snapshot.revision),
        "source_subnet_ref": _subnet_ref(source_subnet_ref),
    }
    body = _json_bytes(dict(snapshot.data))
    if len(body) > _MAX_PROJECT_BYTES or len(snapshot.assets) > _MAX_ASSETS:
        raise ProjectArchiveError("Project archive metadata exceeds its size limit")

    assets = []
    total = len(body) + _MAX_MANIFEST_BYTES
    for asset_id, path in sorted(snapshot.assets.items()):
        _token(asset_id, "asset id")
        if not path.is_file():
            raise ProjectArchiveError(f"Required project asset is unavailable: {asset_id}")
        size = path.stat().st_size
        total += size
        assets.append((asset_id, path, size))
    # Leave room for the member names, local headers and central directory.
    if total + 1024 * len(assets) > MAX_ARCHIVE_BYTES:
        raise ProjectArchiveError("Project exceeds the maximum transferable archive size")

    manifest["data"] = {"size_bytes": len(body), "digest": _digest(body)}
    inventory = {}
    with ZipFile(destination, "w", compression=ZIP_STORED) as archive:
        archive.writestr(ZipInfo("project.json"), body)
        for asset_id, path, size in assets:
            with path.open("rb") as source, archive.open(f"assets/{asset_id}", "w", force_zip64=True) as target:
                checksum = _copy(source, target, size)
            inventory[asset_id] = {"size_bytes": size, "digest": checksum}
        manifest["assets"] = inventory
        snapshot_id = _digest(_json_bytes(manifest))
        archive.writestr(ZipInfo("manifest.json"), _json_bytes({**manifest, "snapshot_id": snapshot_id}))
    return snapshot_id


def _checked_member(archive: ZipFile, name: str, max_bytes: int):
    entry = archive.getinfo(name)
    if entry.compress_type != ZIP_STORED or entry.flag_bits & 1 or not 0 <= entry.file_size <= max_bytes:
        raise ProjectArchiveError("Project archive member has an unsupported format or size")
    return entry


def _checked_record(record: object, entry) -> str:
    if not isinstance(record, dict) or set(record) != {"size_bytes", "digest"}:
        raise ProjectArchiveError("Invalid project archive inventory")
    digest = record["digest"]
    if (type(record["size_bytes"]) is not int or record["size_bytes"] != entry.file_size
            or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
        raise ProjectArchiveError("Project archive inventory does not match the member")
    return digest


@contextmanager
def prepare_project_archive(
    source: Path,
    staging: Path,
    *,
    project_type: str,
    readable_versions: tuple[int, ...],
) -> Iterator[PreparedProject]:
    """Verify every archive member in caller-owned staging before applying any domain writes."""
    try:
        if not 0 < source.stat().st_size <= MAX_ARCHIVE_BYTES:
            raise ProjectArchiveError("Project archive exceeds the transfer limit or is empty")
        with ZipFile(source) as archive:
            entries = archive.namelist()
            if len(entries) > _MAX_ASSETS + 2 or len(set(entries)) != len(entries):
                raise ProjectArchiveError("Invalid project archive member count or repeated member")
            manifest = _json_dict(archive.read(_checked_member(archive, "manifest.json", _MAX_MANIFEST_BYTES)))
            snapshot_id = manifest.pop("snapshot_id", None)
            if (set(manifest) != {"schema", "project_type", "data_version", "project_id", "revision",
                                  "source_subnet_ref", "data", "assets"}
                    or manifest["schema"] != ARCHIVE_SCHEMA or snapshot_id != _digest(_json_bytes(manifest))):
                raise ProjectArchiveError("Invalid project archive manifest")
            if manifest["project_type"] != project_type:
                raise ProjectArchiveError("This application cannot import the project type")
            version = manifest["data_version"]
            if type(version) is not int or version not in readable_versions:
                raise ProjectArchiveError("This application version cannot read the project data format")
            source_id = _token(manifest["project_id"], "project id")
            revision = _revision(manifest["revision"])
            subnet_ref = _subnet_ref(manifest["source_subnet_ref"])
            assets = manifest["assets"]
            if not isinstance(assets, dict) or len(assets) > _MAX_ASSETS:
                raise ProjectArchiveError("Invalid project archive asset inventory")
            names = {f"assets/{_token(key, 'asset id')}" for key in assets}
            if set(entries) != {"manifest.json", "project.json", *names}:
                raise ProjectArchiveError("Project archive contains missing or unexpected members")

            body_entry = _checked_member(archive, "project.json", _MAX_PROJECT_BYTES)
            expected_body = _checked_record(manifest["data"], body_entry)
            asset_entries = {key: _checked_member(archive, f"assets/{key}", MAX_ARCHIVE_BYTES) for key in assets}
            if body_entry.file_size + sum(item.file_size for item in asset_entries.values()) > MAX_ARCHIVE_BYTES:
                raise ProjectArchiveError("Project archive contains too much data")
            body = archive.read(body_entry)
            if _digest(body) != expected_body:
                raise ProjectArchiveError("Project archive data checksum mismatch")
            prepared = {}
            for index, (key, entry) in enumerate(asset_entries.items()):
                expected = _checked_record(assets[key], entry)
                path = staging / f"asset-{index}"
                with archive.open(entry) as stream, path.open("xb") as output:
                    if _copy(stream, output, entry.file_size) != expected:
                        raise ProjectArchiveError("Project archive attachment checksum mismatch")
                prepared[key] = path
            project = PreparedProject(snapshot_id, version, subnet_ref, ProjectSnapshot(source_id, revision, _json_dict(body), prepared))
    except ProjectArchiveError:
        raise
    except (BadZipFile, KeyError, ValueError, RecursionError) as exc:
        raise ProjectArchiveError("Invalid or damaged project archive") from exc
    yield project
