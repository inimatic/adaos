"""Compact, byte-preserving replay evidence for retired Application recovery."""
from __future__ import annotations

from base64 import b64decode, b64encode
import json
import re
import stat

from adaos.services.node_maintenance.storage import digest, read

from .recovery_budget import plain, tree_entries


POINT_ID = re.compile(r"[0-9a-f]{64}\Z")
HISTORY_VERSION = 1
HISTORY_SCHEMA = "adaos.application_recovery.history.v1"
MAX_HISTORY_BYTES = 4 * 1024**2


def history_file(relative, size):
    parts = relative.parts
    journals = {"stable.intent.json", "publication-result.json"}
    if len(parts) == 1 and parts[0] in journals | {"beta.intent.json", ".adaos-recovery.json"}:
        return True
    if parts == ("stable-attempts", "current.json"):
        return True
    if len(parts) == 3 and parts[0] == "stable-attempts":
        if parts[1] == "reviews" and relative.suffix == ".json" and POINT_ID.fullmatch(relative.stem):
            return True
        if POINT_ID.fullmatch(parts[1]) and parts[2] in journals:
            return True
    return size <= 256 * 1024 and relative.name.endswith((
        ".lock", ".receipt.json", ".unchanged.json", ".intent.json", ".pending.json"))


def capture(point):
    files = {}
    size = 0
    for path, info in tree_entries(point):
        if stat.S_ISREG(info.st_mode):
            relative = path.relative_to(point)
            size += info.st_size
            if size > MAX_HISTORY_BYTES or not history_file(relative, info.st_size):
                raise ValueError("Recovery history changed or exceeds the archive size bound")
            with path.open("rb") as stream:
                payload = stream.read(info.st_size + 1)
            after = plain(path)
            if (len(payload) != info.st_size or (after.st_ino, after.st_mtime_ns, after.st_size)
                    != (info.st_ino, info.st_mtime_ns, info.st_size)):
                raise ValueError("Recovery history changed during archival")
            files[relative.as_posix()] = b64encode(payload).decode("ascii")
    return {"schema": HISTORY_SCHEMA, "point_id": point.name, "files": files}, size


def archived_files(folder, point, expected):
    if not POINT_ID.fullmatch(point):
        raise ValueError("Invalid Application recovery history identity")
    path = folder / "history" / f"{point}.json"
    if path.resolve() != path:
        raise ValueError("Invalid Application recovery history location")
    archive = read(path, {})
    if (archive.get("schema") != HISTORY_SCHEMA or archive.get("point_id") != point
            or not isinstance(archive.get("files"), dict) or digest(archive) != expected):
        raise ValueError("Application recovery history failed integrity verification")
    return archive["files"]


def archived_document(folder, relative, checkpoint):
    files = archived_files(folder, relative.parts[0], checkpoint["digest"])
    content = files.get(relative.as_posix().split("/", 1)[1])
    return json.loads(b64decode(content, validate=True)) if content is not None else None


def remove_archived_directory(point, files):
    entries = list(tree_entries(point))
    for path, info in entries:
        if stat.S_ISREG(info.st_mode):
            expected = files.get(path.relative_to(point).as_posix())
            if expected is None or info.st_size > MAX_HISTORY_BYTES:
                raise ValueError("Recovery history has files outside its verified archive")
            with path.open("rb") as stream:
                content = stream.read(info.st_size + 1)
            if len(content) != info.st_size or b64encode(content).decode("ascii") != expected:
                raise ValueError("Recovery history has files outside its verified archive")
    for path, info in reversed(entries):
        if stat.S_ISDIR(info.st_mode):
            path.rmdir()
        else:
            path.unlink()
    point.rmdir()
