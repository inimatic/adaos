from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import copy
import json
import os
from pathlib import Path
import re
import time
import threading
from functools import wraps
from typing import Any


MATERIALIZED_WEBSPACE_DISK_CACHE_SCHEMA = "adaos.webspace.materialized_worker_cache.v1"
MEMBER_SKILL_DECLARATIONS_PREFIX = "member-skill-declarations:"


@dataclass(frozen=True, slots=True)
class DesktopScenariosSnapshot:
    cached_at: float
    expires_at: float
    discovery_stamp: tuple[tuple[str, int, int], ...]
    entries: tuple[tuple[str, ...], ...]
    # Missing exact records are dependencies too: creating an admission receipt
    # or restoring a Candidate must invalidate a previously hidden launcher.
    dependencies: tuple[tuple[str, int, int, int], ...] = ()
    # Current admission identity (including temporary Trial expiration), not a
    # cached allow. Only populated after a coherent addressed catalog read.
    admission_fingerprint: str | None = None
    admission_expires_at: float | None = None


@dataclass(frozen=True, slots=True)
class ResidentMaterializationIdentity:
    cache_key: str
    identity: dict[str, Any]
    created_at: float | None


def _materialized_record_matches(
    record: Mapping[str, Any], *, identity: Mapping[str, Any], cache_mode: str,
) -> bool:
    stored = record.get("identity")
    payload = record.get("materialized_payload")
    if isinstance(payload, Mapping) and payload.get("source_mode") == "workspace":
        catalog = payload.get("catalog")
        if isinstance(catalog, Mapping):
            from adaos.services.applications.presentation import is_local_release_launcher

            apps = catalog.get("apps")
            if isinstance(apps, list) and any(isinstance(item, Mapping) and is_local_release_launcher(item) for item in apps):
                return False
    return (isinstance(stored, Mapping) and dict(stored) == dict(identity)
            and record.get("cache_mode") == cache_mode
            and materialized_payload_release_matches(identity, payload))


def materialized_payload_release_matches(identity: Mapping[str, Any], payload: Any) -> bool:
    """A cache envelope cannot relabel different release or runtime authority."""
    app_id, release = identity.get("application_id"), identity.get("application_release_digest")
    if not app_id and not release:
        return True  # Non-Application/DEV legacy cache profiles.
    if not app_id or not release or not isinstance(payload, Mapping):
        return False
    metadata = payload.get("metadata")
    materialization = metadata.get("materialization") if isinstance(metadata, Mapping) else None
    actual = materialization.get("identity") if isinstance(materialization, Mapping) else None
    application = metadata.get("application") if isinstance(metadata, Mapping) else None
    return bool(
        payload.get("webspace_id") == identity.get("webspace_id")
        and payload.get("scenario_id") == identity.get("scenario_id")
        and isinstance(actual, Mapping) and actual.get("schema") == "adaos.materialization.identity.v1"
        and all(actual.get(key) == identity.get(key) for key in (
            "webspace_id", "scenario_id", "application_id", "application_release_digest",
            "runtime_authority_digest",
        ))
        and isinstance(application, Mapping) and application.get("id") == app_id
        and application.get("release_digest") == release
    )


def _source_cache_locked(function):
    @wraps(function)
    def guarded(self, *args, **kwargs):
        with self._source_lock:
            return function(self, *args, **kwargs)
    return guarded


class MaterializedWebspaceDiskCache:
    """Owns materialization cache paths, persistence, pruning, and invalidation."""

    def __init__(self, *, schema: str = MATERIALIZED_WEBSPACE_DISK_CACHE_SCHEMA) -> None:
        self.schema = str(schema)

    @staticmethod
    def _enabled_by_default(name: str) -> bool:
        raw = os.getenv(name)
        if raw is None:
            return True
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}

    def enabled(self) -> bool:
        return self._enabled_by_default("ADAOS_WEBSPACE_MATERIALIZATION_DISK_CACHE")

    def limit(self) -> int:
        raw = os.getenv("ADAOS_WEBSPACE_MATERIALIZATION_DISK_CACHE_LIMIT")
        try:
            value = int(str(raw or "128").strip())
        except (TypeError, ValueError):
            value = 128
        return max(0, min(value, 4096))

    def root(self) -> Path | None:
        override = str(os.getenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_DIR") or "").strip()
        if override:
            return Path(override)
        try:
            from adaos.services.runtime_paths import current_state_dir

            return Path(current_state_dir()) / "scenario" / "materialization_cache"
        except Exception:
            return None

    def path_for(self, cache_key: str) -> Path | None:
        token = re.sub(r"[^A-Za-z0-9_.:-]+", "-", str(cache_key or "").strip()).strip(".:-_")
        root = self.root()
        if not token or root is None:
            return None
        return root / f"{token}.json"

    def load_record(
        self, cache_key: str, *, identity: Mapping[str, Any], cache_mode: str,
    ) -> dict[str, Any] | None:
        if not self.enabled():
            return None
        path = self.path_for(cache_key)
        if path is None:
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if (not isinstance(raw, dict) or raw.get("schema") != self.schema
                or raw.get("cache_key") != cache_key
                or not _materialized_record_matches(raw, identity=identity, cache_mode=cache_mode)):
            return None
        try:
            path.touch()
        except OSError:
            pass
        return raw

    def store_record(self, cache_key: str, record: Mapping[str, Any]) -> bool:
        if not self.enabled() or self.limit() <= 0:
            return False
        path = self.path_for(cache_key)
        if path is None:
            return False
        payload = dict(record)
        payload["schema"] = self.schema
        payload["cache_key"] = cache_key
        tmp: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
            self.prune(path.parent)
            return True
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    def prune(self, root: Path | None = None) -> None:
        limit = self.limit()
        if limit <= 0:
            return
        target = root or self.root()
        if target is None:
            return
        try:
            files = sorted(
                [path for path in target.glob("*.json") if path.is_file()],
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for path in files[limit:]:
            try:
                path.unlink()
            except OSError:
                pass

    def discard_records(self, predicate: Callable[[Mapping[str, Any]], bool]) -> int:
        root = self.root()
        if root is None or not root.exists():
            return 0
        removed = 0
        for path in root.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(raw, Mapping) or not predicate(raw):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed


class WebspaceCacheState:
    """Own in-memory resolver, materialization, and source metadata caches.

    Callers intentionally receive values, never the mutable cache mappings.
    Eviction, LRU touches, and invalidation therefore have one owner instead of
    being reimplemented by the compatibility runtime facade.
    """

    def __init__(self) -> None:
        self._source_lock = threading.RLock()
        self._webui_declarations: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._skill_declarations: OrderedDict[str, tuple[float, str, list[dict[str, Any]]]] = OrderedDict()
        self._skill_declaration_dependencies: dict[str, frozenset[str]] = {}
        self._skill_declarations_generation = 0
        self._skill_source_fingerprints: dict[str, tuple[float, str]] = {}
        self._resolved_webspaces: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._materialized_webspaces: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._materialized_lock = threading.RLock()
        self._desktop_scenarios: OrderedDict[str, DesktopScenariosSnapshot] = OrderedDict()
        self._desktop_scenarios_generation = 0
        self._local_node_display: tuple[float, dict[str, Any]] = (0.0, {})

    def get_local_node_display(self) -> tuple[float, dict[str, Any]]:
        cached_at, display = self._local_node_display
        return cached_at, dict(display)

    def put_local_node_display(self, cached_at: float, display: Mapping[str, Any]) -> None:
        self._local_node_display = (float(cached_at), dict(display))

    @_source_cache_locked
    def get_webui_declaration(
        self,
        key: str,
    ) -> tuple[tuple[Any, ...], dict[str, Any]] | None:
        return self._webui_declarations.get(key)

    @_source_cache_locked
    def put_webui_declaration(
        self,
        key: str,
        stamp: tuple[Any, ...],
        payload: Mapping[str, Any],
    ) -> None:
        self._webui_declarations[key] = (stamp, dict(payload))

    @_source_cache_locked
    def discard_webui_declaration(self, key: str) -> None:
        self._webui_declarations.pop(key, None)

    @_source_cache_locked
    def get_skill_declarations(
        self,
        key: str,
        *,
        expected_generation: int | None = None,
    ) -> tuple[float, str, list[dict[str, Any]]] | None:
        if expected_generation is not None and expected_generation != self._skill_declarations_generation:
            return None
        cached = self._skill_declarations.get(key)
        if cached is not None:
            self._skill_declarations.move_to_end(key)
        return cached

    @_source_cache_locked
    def skill_declarations_generation(self) -> int:
        return self._skill_declarations_generation

    @_source_cache_locked
    def put_skill_declarations(
        self,
        key: str,
        cached_at: float,
        fingerprint: str,
        declarations: list[dict[str, Any]],
        *,
        dependency_refs: frozenset[str] | None = None,
        expected_generation: int | None = None,
    ) -> bool:
        if expected_generation is not None and expected_generation != self._skill_declarations_generation:
            return False
        self._skill_declarations[key] = (
            float(cached_at),
            str(fingerprint),
            declarations,
        )
        if dependency_refs is not None:
            self._skill_declaration_dependencies[key] = dependency_refs
        else:
            self._skill_declaration_dependencies.pop(key, None)
        self._skill_declarations.move_to_end(key)
        while len(self._skill_declarations) > 128:
            expired, _ = self._skill_declarations.popitem(last=False)
            self._skill_declaration_dependencies.pop(expired, None)
        return True

    @_source_cache_locked
    def clear_skill_declarations(self) -> None:
        self._skill_declarations_generation += 1
        self._skill_declarations.clear()
        self._skill_declaration_dependencies.clear()

    @_source_cache_locked
    def clear_member_skill_declarations(self) -> None:
        self._skill_declarations_generation += 1
        for key in tuple(self._skill_declarations):
            if key.startswith(MEMBER_SKILL_DECLARATIONS_PREFIX):
                self._skill_declarations.pop(key, None)
                self._skill_declaration_dependencies.pop(key, None)

    @_source_cache_locked
    def invalidate_catalog_dependencies(self, refs: tuple[str, ...] | None) -> dict[str, int | str]:
        """Invalidate only catalog inputs depending on changed artifacts.

        None is a conservative compatibility boundary for an unidentified
        mutation. Scenario UI changes never invalidate unrelated skill inputs.
        Source fingerprints are aggregate skill-root identities, so a skill
        change invalidates them while a scenario change leaves them intact.
        """
        if refs is not None and any(not ref.startswith(("skill:", "scenario:")) for ref in refs):
            refs = None  # Unknown aggregate/package dependencies remain fail-safe.
        if refs is None:
            declarations = len(self._skill_declarations)
            fingerprints = len(self._skill_source_fingerprints)
            self.clear_skill_declarations()
            self.clear_skill_source_fingerprints()
            return {"scope": "unknown_dependencies", "skill_declarations": declarations,
                    "skill_fingerprints": fingerprints, "desktop_scenarios": self.clear_desktop_scenarios()}
        skills = frozenset(ref for ref in refs if ref.startswith("skill:"))
        scenarios = frozenset(ref.removeprefix("scenario:") for ref in refs if ref.startswith("scenario:"))
        removed = 0
        for key in tuple(self._skill_declarations):
            dependencies = self._skill_declaration_dependencies.get(key)
            if skills and (dependencies is None or dependencies & skills):
                self._skill_declarations.pop(key, None)
                self._skill_declaration_dependencies.pop(key, None)
                removed += 1
        fingerprints = len(self._skill_source_fingerprints) if skills else 0
        if skills:
            # A cold catalog builder holding a pre-activation selection cut
            # must not republish it after the owner's invalidation event.
            self._skill_declarations_generation += 1
            self.clear_skill_source_fingerprints()
        desktop = 0
        if scenarios:
            # A concurrent cold builder must not republish a pre-event view.
            self._desktop_scenarios_generation += 1
        for key, snapshot in tuple(self._desktop_scenarios.items()):
            # The file/directory stamp checked before every cache hit also
            # detects newly installed or removed scenarios. These entries are
            # the explicit current metadata dependencies of this snapshot.
            if scenarios.intersection(str(entry[0]) for entry in snapshot.entries):
                self._desktop_scenarios.pop(key, None)
                desktop += 1
        return {"scope": "artifact_dependencies", "skill_declarations": removed,
                "skill_fingerprints": fingerprints, "desktop_scenarios": desktop}

    @_source_cache_locked
    def get_skill_source_fingerprint(
        self, key: str, *, expected_generation: int | None = None,
    ) -> tuple[float, str] | None:
        if expected_generation is not None and expected_generation != self._skill_declarations_generation:
            return None
        return self._skill_source_fingerprints.get(key)

    @_source_cache_locked
    def put_skill_source_fingerprint(
        self,
        key: str,
        cached_at: float,
        fingerprint: str,
        *, expected_generation: int | None = None,
    ) -> bool:
        if expected_generation is not None and expected_generation != self._skill_declarations_generation:
            return False
        self._skill_source_fingerprints[key] = (float(cached_at), str(fingerprint))
        return True

    @_source_cache_locked
    def clear_skill_source_fingerprints(self) -> None:
        self._skill_source_fingerprints.clear()

    @_source_cache_locked
    def get_desktop_scenarios(
        self,
        key: str,
    ) -> DesktopScenariosSnapshot | None:
        snapshot = self._desktop_scenarios.get(key)
        if snapshot is not None:
            self._desktop_scenarios.move_to_end(key)
        return snapshot

    @_source_cache_locked
    def desktop_scenarios_generation(self) -> int:
        return self._desktop_scenarios_generation

    @_source_cache_locked
    def put_desktop_scenarios(
        self,
        key: str,
        cached_at: float,
        expires_at: float,
        stamp: tuple[tuple[str, int, int], ...],
        entries: list[tuple[str, ...]],
        *,
        dependencies: tuple[tuple[str, int, int, int], ...] = (),
        expected_generation: int | None = None,
        admission_fingerprint: str | None = None,
        admission_expires_at: float | None = None,
    ) -> bool:
        if expected_generation is not None and expected_generation != self._desktop_scenarios_generation:
            return False
        self._desktop_scenarios[key] = DesktopScenariosSnapshot(
            cached_at, expires_at, stamp, tuple(entries), dependencies,
            admission_fingerprint, admission_expires_at,
        )
        self._desktop_scenarios.move_to_end(key)
        while len(self._desktop_scenarios) > 64:
            self._desktop_scenarios.popitem(last=False)
        return True

    @_source_cache_locked
    def clear_desktop_scenarios(self) -> int:
        total = len(self._desktop_scenarios)
        self._desktop_scenarios_generation += 1
        self._desktop_scenarios.clear()
        return total

    @staticmethod
    def _weight(value: Mapping[str, Any]) -> int:
        try:
            return max(0, int(value.get("_cache_size_bytes") or 0))
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _trim_lru(
        cls,
        cache: OrderedDict[str, dict[str, Any]],
        *,
        max_entries: int,
        max_bytes: int,
    ) -> None:
        entry_limit = max(0, int(max_entries))
        byte_limit = max(0, int(max_bytes))
        while cache and (
            len(cache) > entry_limit
            or sum(cls._weight(item) for item in cache.values()) > byte_limit
        ):
            cache.popitem(last=False)

    def get_resolved_webspace(self, key: str) -> dict[str, Any] | None:
        value = self._resolved_webspaces.get(key)
        if value is not None:
            self._resolved_webspaces.move_to_end(key)
        return value

    def put_resolved_webspace(
        self,
        key: str,
        value: dict[str, Any],
        *,
        max_entries: int,
        max_bytes: int,
    ) -> None:
        self._resolved_webspaces[key] = value
        self._resolved_webspaces.move_to_end(key)
        self._trim_lru(
            self._resolved_webspaces,
            max_entries=max_entries,
            max_bytes=max_bytes,
        )

    def clear_resolved_webspaces(self) -> int:
        count = len(self._resolved_webspaces)
        self._resolved_webspaces.clear()
        return count

    def resolved_webspace_count(self) -> int:
        return len(self._resolved_webspaces)

    def get_materialized_webspace(
        self, key: str, *, identity: Mapping[str, Any], cache_mode: str,
    ) -> dict[str, Any] | None:
        with self._materialized_lock:
            value = self._materialized_webspaces.get(key)
            if value is None or not _materialized_record_matches(value, identity=identity, cache_mode=cache_mode):
                return None
            self._materialized_webspaces.move_to_end(key)
            return value

    def put_materialized_webspace(
        self,
        key: str,
        value: dict[str, Any],
        *,
        max_entries: int,
        max_bytes: int,
    ) -> None:
        with self._materialized_lock:
            self._materialized_webspaces[key] = value
            self._materialized_webspaces.move_to_end(key)
            self._trim_lru(
                self._materialized_webspaces,
                max_entries=max_entries,
                max_bytes=max_bytes,
            )

    def resident_payload_identities(self, webspace_id: str, *, limit: int = 16) -> tuple[ResidentMaterializationIdentity, ...]:
        """Inspect the bounded memory cache without loading disk or touching LRU."""
        if limit <= 0:
            return ()
        result = []
        with self._materialized_lock:
            for key, value in reversed(self._materialized_webspaces.items()):
                identity = value.get("identity")
                if (value.get("cache_mode") != "payload_only" or not isinstance(identity, Mapping)
                        or identity.get("webspace_id") != webspace_id
                        or not isinstance(value.get("materialized_payload"), Mapping)
                        or not value.get("materialized_payload")
                        or not materialized_payload_release_matches(identity, value["materialized_payload"])):
                    continue
                result.append(ResidentMaterializationIdentity(
                    key, copy.deepcopy(dict(identity)), value.get("created_at"),
                ))
                if len(result) >= min(int(limit), 64):
                    break
        return tuple(result)

    def resident_payload_matches(self, key: str, identity: Mapping[str, Any]) -> bool:
        with self._materialized_lock:
            value = self._materialized_webspaces.get(key)
            return bool(value is not None and _materialized_record_matches(
                value, identity=identity, cache_mode="payload_only",
            ) and isinstance(value.get("materialized_payload"), Mapping) and value["materialized_payload"])

    def discard_materialized_webspace(self, key: str) -> None:
        with self._materialized_lock:
            self._materialized_webspaces.pop(key, None)

    def clear_materialized_webspaces(self) -> int:
        with self._materialized_lock:
            count = len(self._materialized_webspaces)
            self._materialized_webspaces.clear()
            return count

    def materialized_webspace_count(self) -> int:
        with self._materialized_lock:
            return len(self._materialized_webspaces)

    def discard_materialized_webspaces(
        self,
        predicate: Callable[[str, Mapping[str, Any]], bool],
    ) -> int:
        with self._materialized_lock:
            removed = 0
            for key, value in tuple(self._materialized_webspaces.items()):
                if predicate(key, value):
                    self._materialized_webspaces.pop(key, None)
                    removed += 1
            return removed
