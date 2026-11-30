from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from typing import Any

import requests

from adaos.services.agent_context import get_ctx
from adaos.services.runtime_paths import current_root_log_snapshots_dir
from adaos.services.storage_hygiene import managed_storage_run

LOG_CATEGORIES: set[str] = {"adaos", "events", "yjs", "skills"}
_MAX_SEARCH_QUERY_CHARS = 512
_MAX_SEARCH_PAGE_SIZE = 200
_MAX_SEARCH_BYTES = 8 * 1024 * 1024
_MAX_SEARCH_BYTES_PER_FILE = 2 * 1024 * 1024


def normalize_log_category(category: str) -> str:
    token = str(category or "").strip().lower()
    if token not in LOG_CATEGORIES:
        raise ValueError(f"unknown_log_category:{token or 'empty'}")
    return token


def root_logs_dir() -> Path:
    ctx = get_ctx()
    raw = ctx.paths.logs_dir()
    path = Path(raw() if callable(raw) else raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def root_log_capture(filename: str, *, save_dir: str | None = None) -> Iterator[Path]:
    safe_name = filename.replace("/", "_").replace("\\", "_")
    if save_dir:
        directory = Path(save_dir).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        yield directory / safe_name
        return
    run = current_root_log_snapshots_dir() / f"capture-{uuid.uuid4().hex}"
    with managed_storage_run(run, owner="root-operations", retention_class="log-snapshot", success_retain_seconds=None) as directory:
        yield directory / safe_name


def _get_directory():
    from adaos.services.registry.subnet_directory import get_directory

    return get_directory()


def _get_hub_link_manager():
    from adaos.services.subnet.link_manager import get_hub_link_manager

    return get_hub_link_manager()


def _status_from_score(score: int) -> str:
    bounded = max(0, min(int(score), 100))
    if bounded >= 85:
        return "healthy"
    if bounded >= 60:
        return "degraded"
    return "unavailable"


def _annotate_log_payload(payload: dict[str, Any], *, scope: str) -> dict[str, Any]:
    source_mode = str(payload.get("source_mode") or "").strip() or None
    items = list(payload.get("items") or []) if isinstance(payload.get("items"), list) else []
    available = bool(payload.get("available"))
    requested_scope = str(scope or "").strip().lower() or "root_local"

    if requested_scope == "subnet_active":
        aggregation = dict(payload.get("aggregation") or {}) if isinstance(payload.get("aggregation"), dict) else {}
        nodes = list(payload.get("nodes") or []) if isinstance(payload.get("nodes"), list) else []
        included_total = int(aggregation.get("included_total") or 0)
        active_total = int(aggregation.get("active_total") or 0)
        ok_total = int(aggregation.get("ok_total") or 0)
        error_total = int(aggregation.get("error_total") or 0)
        item_total = 0
        nodes_with_items = 0
        for node in nodes:
            if not isinstance(node, dict):
                continue
            logs = dict(node.get("logs") or {}) if isinstance(node.get("logs"), dict) else {}
            node_items = list(logs.get("items") or []) if isinstance(logs.get("items"), list) else []
            item_count = len(node_items)
            item_total += item_count
            if item_count > 0:
                nodes_with_items += 1
        if included_total <= 0 and active_total <= 0:
            score = 30
            summary = "no active subnet nodes were available for this log read"
        elif included_total <= 0:
            score = 35
            summary = "active subnet nodes exist but none were included in this log read"
        elif ok_total <= 0:
            score = 35
            summary = "subnet log transport reached no successful node responses"
        elif ok_total == included_total and item_total > 0:
            score = 100
            summary = "subnet-active log aggregation succeeded and returned matching files"
        elif ok_total == included_total:
            score = 78
            summary = "subnet-active log aggregation transport succeeded but returned no matching files"
        else:
            score = 68
            summary = "subnet-active log aggregation returned partial results"
        payload["provenance"] = {
            "scope": "subnet_active",
            "source_mode": source_mode or "hub_active_subnet_nodes",
            "summary": "aggregated from the currently active subnet runtime through hub/root visibility",
            "runtime_dependency": "active_subnet_runtime",
        }
        payload["health"] = {
            "status": _status_from_score(score),
            "score": score,
            "summary": summary,
            "signals": {
                "active_total": active_total,
                "included_total": included_total,
                "ok_total": ok_total,
                "error_total": error_total,
                "nodes_with_items": nodes_with_items,
                "item_total": item_total,
            },
        }
        return payload

    error = str(payload.get("error") or "").strip() or None
    requested_file = str(((payload.get("query") or {}) if isinstance(payload.get("query"), dict) else {}).get("file") or "").strip() or None
    if error == "path_outside_logs_dir":
        score = 5
        summary = "requested path was outside the allowed local logs directory"
    elif requested_file and items:
        score = 100
        summary = "requested file was resolved inside the local logs directory"
    elif requested_file:
        score = 55
        summary = "requested file was not available as a matching local log"
    elif available and items:
        score = 100
        summary = "local logs directory returned matching files"
    elif available:
        score = 72
        summary = "local logs directory was readable but no matching files were found"
    else:
        score = 35
        summary = "local logs were unavailable for this request"
    provenance_summary = "read from a local logs directory visible to the current source node"
    if source_mode == "root_local_logs_dir":
        provenance_summary = "read from the root-hosting machine's local logs directory"
    elif source_mode == "node_local_logs_dir":
        provenance_summary = "read from a subnet node's local logs directory"
    payload["provenance"] = {
        "scope": "root_local",
        "source_mode": source_mode or "root_local_logs_dir",
        "summary": provenance_summary,
        "runtime_dependency": "none",
    }
    payload["health"] = {
        "status": _status_from_score(score),
        "score": score,
        "summary": summary,
        "signals": {
            "item_total": len(items),
            "requested_file": requested_file,
            "error": error,
        },
    }
    return payload


def tail_text_lines(path: Path, *, max_lines: int) -> list[str]:
    if max_lines <= 0 or not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8", errors="ignore").splitlines()[-max_lines:]
    except Exception:
        return []


def _search_cursor(*, query: str, cursor_scope: str, offset: int) -> str:
    payload = {
        "v": 1,
        "q": hashlib.sha256(
            f"{cursor_scope}\0{query.casefold()}".encode("utf-8")
        ).hexdigest()[:16],
        "o": max(0, int(offset)),
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return encoded.rstrip("=")


def _search_cursor_offset(
    cursor: str | None,
    *,
    query: str,
    cursor_scope: str,
) -> int:
    token = str(cursor or "").strip()
    if not token:
        return 0
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        expected = hashlib.sha256(
            f"{cursor_scope}\0{query.casefold()}".encode("utf-8")
        ).hexdigest()[:16]
        if payload.get("v") != 1 or payload.get("q") != expected:
            raise ValueError
        offset = int(payload.get("o"))
        if offset < 0:
            raise ValueError
        return offset
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ValueError("invalid_log_search_cursor") from exc


def _tail_text_window(path: Path, *, max_bytes: int) -> tuple[list[str], int, bool]:
    """Read a bounded tail without loading an arbitrarily large log into memory."""

    size = max(0, int(path.stat().st_size))
    read_bytes = min(size, max(1, int(max_bytes)))
    with path.open("rb") as stream:
        start = max(0, size - read_bytes)
        stream.seek(start)
        raw = stream.read(read_bytes)
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        # The first line can begin before the bounded tail window.
        lines = lines[1:]
    return lines, len(raw), start > 0


def _search_match_excerpt(
    line: str,
    *,
    folded_query: str,
    max_chars: int = 1024,
) -> tuple[str, int, bool]:
    """Return a bounded excerpt around the first matching term."""

    if len(line) <= max_chars:
        return line, 0, False
    match_at = line.casefold().find(folded_query) if folded_query else 0
    match_at = max(0, match_at)
    context_before = min(384, max_chars // 2)
    start = max(0, match_at - context_before)
    end = min(len(line), start + max_chars)
    if end == len(line):
        start = max(0, end - max_chars)
    return line[start:end], start, start > 0 or end < len(line)


def search_text_content(
    candidates: list[Path],
    *,
    query: str,
    cursor: str | None,
    page_size: int,
    cursor_scope: str,
    relative_to: Path | None = None,
) -> dict[str, Any]:
    """Search bounded tails of service-resolved text files.

    Callers must resolve and authorize ``candidates`` before calling this
    helper. The opaque cursor is bound to both the query and the caller's
    logical scope, so it cannot be replayed against another log source.
    """

    normalized_query = str(query or "").strip()
    if len(normalized_query) > _MAX_SEARCH_QUERY_CHARS:
        raise ValueError("log_search_query_too_long")
    bounded_page_size = max(1, min(int(page_size), _MAX_SEARCH_PAGE_SIZE))
    normalized_scope = str(cursor_scope or "").strip()
    if not normalized_scope:
        raise ValueError("log_search_cursor_scope_required")
    offset = _search_cursor_offset(
        cursor,
        query=normalized_query,
        cursor_scope=normalized_scope,
    )
    required_matches = offset + bounded_page_size + 1
    folded_query = normalized_query.casefold()
    matches: list[dict[str, Any]] = []
    scanned_bytes = 0
    scanned_files = 0
    truncated = False

    for path in candidates:
        remaining = _MAX_SEARCH_BYTES - scanned_bytes
        if remaining <= 0 or len(matches) >= required_matches:
            truncated = truncated or remaining <= 0
            break
        lines, read_bytes, file_truncated = _tail_text_window(
            path,
            max_bytes=min(remaining, _MAX_SEARCH_BYTES_PER_FILE),
        )
        scanned_bytes += read_bytes
        scanned_files += 1
        truncated = truncated or file_truncated
        modified_at = float(path.stat().st_mtime)
        for line_from_end, line in enumerate(reversed(lines), start=1):
            if folded_query and folded_query not in line.casefold():
                continue
            clipped, text_start, text_truncated = _search_match_excerpt(
                line,
                folded_query=folded_query,
            )
            matches.append(
                {
                    "file": path.name,
                    "rel": path.relative_to(relative_to).as_posix() if relative_to is not None else path.name,
                    "modified_at": modified_at,
                    "line_from_end": line_from_end,
                    "text": clipped,
                    "text_start": text_start,
                    "text_truncated": text_truncated,
                }
            )
            if len(matches) >= required_matches:
                break

    page = matches[offset : offset + bounded_page_size]
    has_more = len(matches) > offset + bounded_page_size
    next_offset = offset + len(page)
    return {
        "schema": "adaos.logs.content_search.v1",
        "query": normalized_query,
        "page_size": bounded_page_size,
        "cursor": str(cursor or "").strip() or None,
        "next_cursor": (
            _search_cursor(
                query=normalized_query,
                cursor_scope=normalized_scope,
                offset=next_offset,
            )
            if has_more
            else None
        ),
        "has_more": has_more,
        "matches": page,
        "scanned_files": scanned_files,
        "scanned_bytes": scanned_bytes,
        "truncated": truncated,
    }


def match_log_category(category: str, name: str, *, contains: str | None = None, skill: str | None = None) -> bool:
    token = str(name or "").strip()
    contains_token = str(contains or "").strip()
    if contains_token and contains_token not in token:
        return False
    if category == "adaos":
        return token == "adaos.log" or token.startswith("adaos.log.")
    if category == "events":
        return token == "events.log" or token.startswith("events.log.")
    if category == "yjs":
        return token == "yjs_load_mark.jsonl" or "yjs" in token
    if category == "skills":
        if token == "service.log" or not token.startswith("service.") or not token.endswith(".log"):
            return False
        skill_token = str(skill or "").strip()
        if not skill_token:
            return True
        base = f"service.{skill_token}"
        return token == f"{base}.log" or (token.startswith(f"{base}.") and token.endswith(".log"))
    return False


def list_local_logs(
    *,
    category: str,
    limit: int = 5,
    lines: int = 200,
    contains: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    skill: str | None = None,
    file: str | None = None,
    logs_dir: Path | None = None,
    source_mode: str = "root_local_logs_dir",
) -> dict[str, Any]:
    category_token = normalize_log_category(category)
    target_logs_dir = (logs_dir or root_logs_dir()).resolve()
    max_files = max(1, min(int(limit), 50))
    max_lines = max(1, min(int(lines), 2000))
    requested_file = str(file or "").strip().replace("\\", "/")
    items: list[dict[str, Any]] = []
    content_query = str(query or "").strip()
    candidates: list[Path] = []

    if requested_file:
        path = (target_logs_dir / requested_file).resolve()
        if not path.is_file() and Path(requested_file).name == requested_file and category_token != "skills":
            path = (target_logs_dir / "core" / requested_file).resolve()
        if not path.is_relative_to(target_logs_dir):
            return _annotate_log_payload({
                "category": category_token,
                "source_mode": source_mode,
                "available": False,
                "error": "path_outside_logs_dir",
                "query": {"limit": max_files, "lines": max_lines, "contains": contains, "content": content_query or None, "skill": skill, "file": requested_file},
                "items": [],
            }, scope="root_local")
        if path.exists() and path.is_file() and match_log_category(category_token, path.name, contains=contains, skill=skill):
            candidates.append(path)
    else:
        entries = chain(target_logs_dir.glob("*"), target_logs_dir.glob("core/*"))
        if category_token == "skills":
            entries = chain(
                entries,
                target_logs_dir.glob("skills/*/*/service.*.log"),
                target_logs_dir.glob("applications/*/*/*/service.*.log"),
            )
        for entry in entries:
            if not entry.is_file():
                continue
            if match_log_category(category_token, entry.name, contains=contains, skill=skill) and entry.resolve().is_relative_to(target_logs_dir):
                candidates.append(entry)
    candidates.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0.0, reverse=True)
    for path in candidates[:max_files]:
        stat = path.stat()
        item = {
            "name": path.name,
            "rel": path.relative_to(target_logs_dir).as_posix(),
            "size_bytes": int(stat.st_size),
            "modified_at": float(stat.st_mtime),
        }
        if not content_query:
            item["tail"] = tail_text_lines(path, max_lines=max_lines)
        items.append(item)
    payload = {
        "category": category_token,
        "source_mode": source_mode,
        "available": bool(items) if requested_file else True,
        "query": {"limit": max_files, "lines": max_lines, "contains": contains, "content": content_query or None, "skill": skill, "file": requested_file or None},
        "items": items,
    }
    if content_query:
        payload["content_search"] = search_text_content(
            candidates[:max_files],
            query=content_query,
            cursor=cursor,
            page_size=page_size,
            relative_to=target_logs_dir,
            cursor_scope="|".join(
                (
                    category_token,
                    str(skill or ""),
                    str(contains or ""),
                    requested_file,
                )
            ),
        )
    return _annotate_log_payload(payload, scope="root_local")


def _member_log_url(base_url: str, category: str) -> str:
    return f"{str(base_url).rstrip('/')}/api/node/logs/{category}"


def _request_member_logs(
    *,
    base_url: str,
    category: str,
    token: str,
    limit: int,
    lines: int,
    contains: str | None,
    query: str | None,
    cursor: str | None,
    page_size: int,
    skill: str | None,
    file: str | None,
    timeout: float,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": int(limit), "lines": int(lines)}
    if contains:
        params["contains"] = str(contains)
    if query:
        params["query"] = str(query)
    if cursor:
        params["cursor"] = str(cursor)
    params["page_size"] = int(page_size)
    if skill:
        params["skill"] = str(skill)
    if file:
        params["file"] = str(file)
    response = requests.get(
        _member_log_url(base_url, category),
        headers={"X-AdaOS-Token": token},
        params=params,
        timeout=float(timeout),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("member_log_payload_invalid")
    return payload


async def aggregate_subnet_logs(
    *,
    category: str,
    subnet_id: str,
    limit: int = 5,
    lines: int = 200,
    contains: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    skill: str | None = None,
    file: str | None = None,
    include_hub: bool = True,
    timeout: float = 5.0,
) -> dict[str, Any]:
    category_token = normalize_log_category(category)
    effective_subnet_id = str(subnet_id or "").strip()
    if not effective_subnet_id:
        raise ValueError("subnet_id is required")
    ctx = get_ctx()
    conf = getattr(ctx, "config", None)
    current_node_id = str(getattr(conf, "node_id", None) or "").strip()
    current_subnet_id = str(getattr(conf, "subnet_id", None) or "").strip()
    current_role = str(getattr(conf, "role", None) or "").strip().lower()
    internal_token = str(getattr(conf, "token", None) or os.getenv("ADAOS_TOKEN") or "").strip()
    directory = _get_directory()
    known_nodes = [
        dict(item)
        for item in directory.list_known_nodes()
        if str(item.get("subnet_id") or "").strip() == effective_subnet_id
    ]
    link_snapshot = _get_hub_link_manager().snapshot()
    connected_members = {
        str(item.get("node_id") or "").strip(): dict(item)
        for item in list(link_snapshot.get("members") or [])
        if str(item.get("node_id") or "").strip()
    }
    aggregated_at = time.time()

    active_nodes: list[dict[str, Any]] = []
    for item in known_nodes:
        node_id = str(item.get("node_id") or "").strip()
        if not node_id:
            continue
        connected = node_id in connected_members
        online = bool(item.get("online"))
        if online or connected:
            active_nodes.append(item)

    nodes: list[dict[str, Any]] = []
    if include_hub and current_role == "hub" and current_subnet_id == effective_subnet_id:
        nodes.append(
            {
                "node_id": current_node_id or "hub",
                "hostname": getattr(conf, "hostname", None),
                "roles": ["hub"],
                "online": True,
                "connected": True,
                "base_url": None,
                "source": "hub_local_logs_dir",
                "ok": True,
                "logs": list_local_logs(
                    category=category_token,
                    limit=limit,
                    lines=lines,
                    contains=contains,
                    query=query,
                    cursor=cursor,
                    page_size=page_size,
                    skill=skill,
                    file=file,
                    source_mode="node_local_logs_dir",
                ),
            }
        )

    async def _collect_member(node: dict[str, Any]) -> dict[str, Any]:
        node_id = str(node.get("node_id") or "").strip()
        base_url = str(node.get("base_url") or "").strip()
        connected = node_id in connected_members
        payload: dict[str, Any] = {
            "node_id": node_id,
            "hostname": node.get("hostname"),
            "roles": list(node.get("roles") or []),
            "online": bool(node.get("online")),
            "connected": connected,
            "base_url": base_url or None,
            "runtime_projection": dict(node.get("runtime_projection") or {}) if isinstance(node.get("runtime_projection"), dict) else {},
            "source": "member_http_api",
        }
        if current_node_id and node_id == current_node_id:
            payload["ok"] = True
            payload["source"] = "hub_local_logs_dir"
            payload["logs"] = list_local_logs(
                category=category_token,
                limit=limit,
                lines=lines,
                contains=contains,
                query=query,
                cursor=cursor,
                page_size=page_size,
                skill=skill,
                file=file,
                source_mode="node_local_logs_dir",
            )
            return payload
        if not base_url:
            payload["ok"] = False
            payload["error"] = "member_base_url_missing"
            return payload
        if not internal_token:
            payload["ok"] = False
            payload["error"] = "internal_token_missing"
            return payload
        try:
            response = await asyncio.to_thread(
                _request_member_logs,
                base_url=base_url,
                category=category_token,
                token=internal_token,
                limit=limit,
                lines=lines,
                contains=contains,
                query=query,
                cursor=cursor,
                page_size=page_size,
                skill=skill,
                file=file,
                timeout=timeout,
            )
            payload["ok"] = True
            payload["logs"] = response.get("logs") if isinstance(response.get("logs"), dict) else response
            return payload
        except Exception as exc:
            payload["ok"] = False
            payload["error"] = f"{type(exc).__name__}: {exc}"
            return payload

    member_nodes = [item for item in active_nodes if str(item.get("node_id") or "").strip() != current_node_id]
    if member_nodes:
        nodes.extend(await asyncio.gather(*[_collect_member(item) for item in member_nodes]))

    ok_total = sum(1 for item in nodes if bool(item.get("ok")))
    return _annotate_log_payload({
        "category": category_token,
        "source_mode": "hub_active_subnet_nodes",
        "available": bool(nodes),
        "subnet_id": effective_subnet_id,
        "query": {
            "limit": max(1, min(int(limit), 50)),
            "lines": max(1, min(int(lines), 2000)),
            "contains": contains,
            "content": str(query or "").strip() or None,
            "cursor": str(cursor or "").strip() or None,
            "page_size": max(1, min(int(page_size), _MAX_SEARCH_PAGE_SIZE)),
            "skill": skill,
            "file": file,
            "include_hub": bool(include_hub),
            "scope": "subnet_active",
        },
        "aggregation": {
            "aggregated_at": aggregated_at,
            "known_total": len(known_nodes),
            "active_total": len(active_nodes),
            "connected_total": len(connected_members),
            "included_total": len(nodes),
            "ok_total": ok_total,
            "error_total": max(0, len(nodes) - ok_total),
        },
        "nodes": nodes,
    }, scope="subnet_active")
