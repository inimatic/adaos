"""Disposable small projections of large durable JSON journals."""
from __future__ import annotations
import copy
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from adaos.services.artifact_pipeline.storage import atomic_write_json


@lru_cache(maxsize=2048)
def _read_summary(cache: Path, fingerprint: tuple[int, ...], inode: int) -> dict[str, Any]:
    cached = json.loads(cache.read_text(encoding="utf-8"))
    if (isinstance(cached, dict) and cached.get("source_stat") == list(fingerprint)
            and cached.get("source_inode", inode) == inode and isinstance(cached.get("summary"), dict)):
        return cached["summary"]
    raise ValueError("Stale operation summary")


def stat_bound_projection(source: Path, cache: Path, project: Callable[[], dict[str, Any]],
                          *, observed_stat: os.stat_result | None = None) -> dict[str, Any]:
    # Windows DirEntry.stat can omit the file ID, which changes on atomic replacement.
    stat = observed_stat if observed_stat and observed_stat.st_ino else source.stat()
    fingerprint = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    try:
        return copy.deepcopy(_read_summary(cache, fingerprint, stat.st_ino))
    except (OSError, ValueError):
        pass
    summary = project()
    current = source.stat()
    if fingerprint == (current.st_mtime_ns, current.st_ctime_ns, current.st_size) and stat.st_ino == current.st_ino:
        try:
            atomic_write_json(cache, {"source_stat": fingerprint, "source_inode": current.st_ino, "summary": summary})
        except OSError:
            pass
    return summary
