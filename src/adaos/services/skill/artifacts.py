from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, AsyncIterable, Mapping
from uuid import uuid4

import anyio

from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment


_DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
LEGACY_UPLOAD_DATA_PREFIX = "files/uploads/"


def skill_upload_max_bytes() -> int:
    raw = str(os.getenv("ADAOS_SKILL_UPLOAD_MAX_BYTES") or "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_MAX_BYTES


def _clean_segment(value: str, *, fallback: str) -> str:
    token = str(value or "").strip().replace("\\", "_").replace("/", "_")
    out = []
    for ch in token:
        if ch.isalnum() or ch in {"-", "_", "."}:
            out.append(ch)
        else:
            out.append("_")
    cleaned = "".join(out).strip("._ ")
    return (cleaned or fallback)[:120]


def _safe_skill_name(value: str) -> str:
    token = str(value or "").strip()
    cleaned = _clean_segment(token, fallback="")
    if not cleaned or cleaned != token:
        raise ValueError("invalid skill name")
    return cleaned


def safe_upload_relative_path(filename: str) -> Path:
    parts = [
        _clean_segment(part, fallback="")
        for part in str(filename or "").replace("\\", "/").split("/")
        if part.strip() and part.strip() not in {".", ".."}
    ]
    parts = [part for part in parts if part]
    if not parts:
        parts = ["upload.bin"]
    return Path(*parts)


def _upload_inbox(skills_root: Path, skill_name: str) -> Path:
    safe_skill_name = _safe_skill_name(skill_name)
    env = SkillRuntimeEnvironment(skills_root=skills_root.resolve(), skill_name=safe_skill_name)
    root = env.runtime_root / "upload-inbox"
    if root != root.resolve():
        raise ValueError("linked upload inbox requires explicit storage admission")
    return root


def _unlinked_upload_path(root: Path, relative: Path) -> Path:
    target = root / relative
    if not target.is_relative_to(root) or target != target.resolve():
        raise ValueError("linked or escaping upload path")
    return target


def skill_upload_dir(skills_root: Path, skill_name: str, *, purpose: str | None = None) -> Path:
    root = _upload_inbox(skills_root, skill_name)
    purpose_token = _clean_segment(str(purpose or "default"), fallback="default")
    return _unlinked_upload_path(root, Path(purpose_token))


def skill_files_dir(skills_root: Path, skill_name: str) -> Path:
    safe_skill_name = _safe_skill_name(skill_name)
    env = SkillRuntimeEnvironment(skills_root=Path(skills_root), skill_name=safe_skill_name)
    return env.files_dir().resolve()


def _normalized_skill_file_path(relative_path: str) -> Path:
    raw = str(relative_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw:
        raise ValueError("skill file path must be relative")
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("skill file path must be normalized")
    return Path(*parts)


def resolve_skill_file_path(*, skills_root: Path, skill_name: str, relative_path: str) -> Path:
    relative = _normalized_skill_file_path(relative_path)
    if relative.parts[0] == "uploads" and len(relative.parts) >= 3:
        inbox = _upload_inbox(skills_root, skill_name)
        staged = _unlinked_upload_path(inbox, Path(*relative.parts[1:]))
        if staged.is_file():
            return staged
    root = skill_files_dir(skills_root, skill_name)
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise ValueError("skill file path escapes skill file directory")
    return target


def rehome_legacy_upload(
    *, skills_root: Path, skill_name: str, version: str, relative_path: str, sha256: str,
    apply: bool = False,
) -> dict[str, Any]:
    """Keep a verified upload addressable without including it in release data."""
    relative = _normalized_skill_file_path(relative_path)
    if relative.parts[0] != "uploads" or len(relative.parts) < 3:
        raise ValueError("the file must be in the legacy upload directory")
    if not re.fullmatch(r"[a-f0-9]{64}", sha256) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][\w.+-]+)?", version):
        raise ValueError("an exact component version and lowercase SHA-256 are required")

    inbox = _upload_inbox(skills_root, skill_name)
    env = SkillRuntimeEnvironment(skills_root=skills_root.resolve(), skill_name=skill_name)
    source = _unlinked_upload_path(env.runtime_root, env.files_dir(version).relative_to(env.runtime_root) / relative)
    target = _unlinked_upload_path(inbox, Path(*relative.parts[1:]))

    def verify(path: Path) -> int:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
                raise ValueError("the upload no longer matches the reviewed digest")
            return os.fstat(stream.fileno()).st_size

    def review() -> dict[str, Any]:
        if source.exists() and target.exists():
            raise FileExistsError("the upload inbox already contains that name")
        retained = not source.exists()
        return {
            "ok": True, "status": "retained" if retained else "reviewed",
            "skill": skill_name, "version": version, "relative_path": relative.as_posix(),
            "sha256": sha256, "size_bytes": verify(target if retained else source),
        }

    if not apply:
        return review()
    with mutation_lock(inbox / ".upload.lock"):
        result = review()
        if result["status"] == "reviewed":
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            result.update(status="retained", size_bytes=verify(target))
        return result


def _dedupe_destination(path: Path, legacy: Path) -> Path:
    if not path.exists() and not legacy.exists():
        return path
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stem = path.stem or "upload"
    suffix = path.suffix
    for idx in range(1, 1000):
        candidate = path.with_name(f"{stem}-{stamp}-{idx}{suffix}")
        if not candidate.exists() and not legacy.with_name(candidate.name).exists():
            return candidate
    raise ValueError("too many upload name collisions")


async def store_skill_upload(
    *,
    skills_root: Path,
    skill_name: str,
    filename: str,
    chunks: AsyncIterable[bytes],
    purpose: str | None = None,
    content_type: str | None = None,
    max_bytes: int | None = None,
    expected_size_bytes: int | None = None,
) -> dict[str, Any]:
    target_dir = skill_upload_dir(skills_root, skill_name, purpose=purpose)
    inbox = target_dir.parent
    relative = safe_upload_relative_path(filename)
    destination = _unlinked_upload_path(target_dir, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f".{uuid4().hex}.upload")
    limit = int(max_bytes or skill_upload_max_bytes())
    total = 0
    digest = hashlib.sha256()

    try:
        async with await anyio.open_file(tmp, "xb") as fh:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                if limit > 0 and total > limit:
                    raise ValueError(f"upload exceeds max size: {limit} bytes")
                digest.update(chunk)
                await fh.write(chunk)
        if expected_size_bytes is not None and total != int(expected_size_bytes):
            raise ValueError(
                f"upload size mismatch: expected {int(expected_size_bytes)} bytes, received {total} bytes"
            )
        def finish() -> Path:
            with mutation_lock(inbox / ".upload.lock"):
                legacy = skill_files_dir(skills_root, skill_name) / "uploads" / destination.relative_to(inbox)
                target = _dedupe_destination(destination, legacy)
                os.replace(tmp, target)
                return target

        target = await anyio.to_thread.run_sync(finish)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass

    purpose_token = target_dir.name
    artifact_id = f"skill_file:{skill_name}:{purpose_token}:{digest.hexdigest()[:16]}"
    artifact_ref: dict[str, Any] = {
        "id": artifact_id,
        "artifact_id": artifact_id,
        "kind": "skill_file",
        "skill": skill_name,
        "purpose": purpose_token,
        "name": target.name,
        "relative_path": (Path("uploads") / target.relative_to(inbox)).as_posix(),
        "path": str(target),
        "uri": target.as_uri(),
        "local_path": str(target),
        "stored_path": str(target),
        "size_bytes": total,
        "sha256": digest.hexdigest(),
    }
    if content_type:
        artifact_ref["mime"] = str(content_type)

    return {
        "ok": True,
        "artifact_ref": artifact_ref,
        "file": artifact_ref,
    }


def request_upload_metadata(headers: Mapping[str, Any]) -> dict[str, Any]:
    content_type = str(headers.get("content-type") or "").strip()
    content_length = str(headers.get("content-length") or "").strip()
    size_bytes: int | None = None
    if content_length:
        try:
            size_bytes = int(content_length)
        except ValueError:
            size_bytes = None
    return {
        "content_type": content_type or None,
        "content_length": size_bytes,
    }
