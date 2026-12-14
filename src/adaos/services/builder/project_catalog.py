from __future__ import annotations

import json
import copy
import threading
import time
import hashlib
import logging
from stat import S_ISREG
from concurrent.futures import Future, ThreadPoolExecutor
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

from adaos.sdk.developer import compositions as project_compositions
from adaos.services.agent_context import get_ctx
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.builder.workbench import safe_source_webspace_id
from adaos.services.runtime_paths import current_state_dir
from adaos.services.builder.catalog_file_metadata import (
    CatalogFileMetadata, compact_summary, file_key, prompt_source_signature,
)

_log = logging.getLogger(__name__)
_METADATA_READY: OrderedDict[str, bool] = OrderedDict()
_METADATA_REFRESHING: set[str] = set()
_METADATA_LAST_ATTEMPT: dict[str, float] = {}
_METADATA_INFLIGHT: dict[str, Future] = {}
_METADATA_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="adaos-catalog-metadata")


_MANIFEST_NAMES = {
    "project": ("project.yaml",),
    "scenario": ("scenario.yaml",),
    "skill": ("skill.yaml",),
}
_CATALOG_MANIFEST_FIELDS = {
    "catalog",
    "components",
    "depends",
    "description",
    "entrypoints",
    "id",
    "kind",
    "name",
    "profiles",
    "title",
    "version",
}
_CATALOG_MANIFEST_BOUNDARIES = {
    "conversation",
    "data_projections",
    "data_routes",
    "events",
    "routes",
    "runtime",
    "tools",
    "ui",
}
_MANIFEST_HEADER_CACHE_LIMIT = 1024
_MANIFEST_HEADER_CACHE: OrderedDict[str, tuple[tuple[int, int], dict[str, Any]]] = OrderedDict()
_MANIFEST_HEADER_CACHE_LOCK = threading.RLock()
_PROMPT_SUMMARY_CACHE: OrderedDict[str, tuple[tuple[int, int, int, int, int], dict[str, Any]]] = OrderedDict()
def _kind(value: Any) -> str:
    token = str(value or "").strip().lower().rstrip("s")
    if token not in {"", "project", "scenario", "skill"}:
        raise ValueError("kind must be project, scenario, or skill")
    return token


def _read_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        if path.suffix.lower() == ".json":
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        else:
            value = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _catalog_header_complete(value: Mapping[str, Any]) -> bool:
    return bool(value.get("id") or value.get("name")) and bool(value.get("version")) and "description" in value


def _read_yaml_catalog_header(path: Path) -> dict[str, Any]:
    try:
        events = yaml.parse(path.read_text(encoding="utf-8-sig"))
        result: dict[str, Any] = {}
        depth = 0
        root_key: str | None = None
        collecting_depends = False
        for event in events:
            if isinstance(event, yaml.events.MappingStartEvent):
                if depth == 0:
                    depth = 1
                    continue
                if depth == 1 and root_key is not None:
                    if root_key in _CATALOG_MANIFEST_BOUNDARIES and _catalog_header_complete(result):
                        break
                    root_key = None
                depth += 1
                continue
            if isinstance(event, yaml.events.SequenceStartEvent):
                if depth == 1 and root_key is not None:
                    if root_key == "depends":
                        result["depends"] = []
                        collecting_depends = True
                    elif root_key in _CATALOG_MANIFEST_BOUNDARIES and _catalog_header_complete(result):
                        break
                    root_key = None
                depth += 1
                continue
            if isinstance(event, yaml.events.MappingEndEvent):
                depth -= 1
                continue
            if isinstance(event, yaml.events.SequenceEndEvent):
                if collecting_depends and depth == 2:
                    collecting_depends = False
                depth -= 1
                continue
            if not isinstance(event, yaml.events.ScalarEvent):
                continue
            if collecting_depends and depth == 2:
                result["depends"].append(event.value)
                continue
            if depth != 1:
                continue
            if root_key is None:
                root_key = event.value
                continue
            if root_key in _CATALOG_MANIFEST_FIELDS:
                result[root_key] = event.value
            elif root_key in _CATALOG_MANIFEST_BOUNDARIES and _catalog_header_complete(result):
                break
            root_key = None
        return result
    except (OSError, ValueError, yaml.YAMLError):
        return {}


def _read_catalog_manifest(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError:
        return {}
    identity = (int(stat.st_mtime_ns), int(stat.st_size))
    cache_key = str(path)
    with _MANIFEST_HEADER_CACHE_LOCK:
        cached = _MANIFEST_HEADER_CACHE.get(cache_key)
        if cached is not None and cached[0] == identity:
            _MANIFEST_HEADER_CACHE.move_to_end(cache_key)
            return dict(cached[1])

    if path.name == "project.yaml":
        value = {
            key: item
            for key, item in _read_mapping(path).items()
            if key in _CATALOG_MANIFEST_FIELDS
        }
    elif path.suffix.lower() != ".json":
        value = _read_yaml_catalog_header(path)
    else:
        value = {key: item for key, item in _read_mapping(path).items() if key in _CATALOG_MANIFEST_FIELDS}
    with _MANIFEST_HEADER_CACHE_LOCK:
        _MANIFEST_HEADER_CACHE[cache_key] = (identity, dict(value))
        _MANIFEST_HEADER_CACHE.move_to_end(cache_key)
        while len(_MANIFEST_HEADER_CACHE) > _MANIFEST_HEADER_CACHE_LIMIT:
            _MANIFEST_HEADER_CACHE.popitem(last=False)
    return value


def _manifest(root: Path, kind: str) -> tuple[Path | None, dict[str, Any]]:
    for name in _MANIFEST_NAMES[kind]:
        path = root / name
        if path.is_file():
            return path, _read_catalog_manifest(path)
    return None, {}


def _observe_prompt_summary(path: Path) -> tuple[dict[str, Any], tuple[int, int, int, int, int] | None]:
    key = str(path)
    try:
        metadata = path.stat()
    except FileNotFoundError:
        metadata = None
    if metadata is None or not S_ISREG(metadata.st_mode):
        with _MANIFEST_HEADER_CACHE_LOCK:
            _PROMPT_SUMMARY_CACHE.pop(key, None)
        return compact_summary({}), None

    signature = prompt_source_signature(metadata)
    with _MANIFEST_HEADER_CACHE_LOCK:
        cached = _PROMPT_SUMMARY_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            _PROMPT_SUMMARY_CACHE.move_to_end(key)
            return copy.deepcopy(cached[1]), signature

    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return compact_summary({}), None
    if not isinstance(state, Mapping):
        return compact_summary({}), None
    summary = compact_summary(state)
    with _MANIFEST_HEADER_CACHE_LOCK:
        _PROMPT_SUMMARY_CACHE[key] = (signature, summary)
        while len(_PROMPT_SUMMARY_CACHE) > 4096:
            _PROMPT_SUMMARY_CACHE.popitem(last=False)
    return copy.deepcopy(summary), signature


def _prompt_summary(root: Path) -> dict[str, Any]:
    return _observe_prompt_summary(root / "prompt_state.json")[0]


def _latest_activity(values: list[Any]) -> str | None:
    timestamps = []
    for value in values:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        timestamps.append(parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed)
    return max(timestamps).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if timestamps else None


@dataclass(slots=True)
class BuilderProjectCatalogService:
    skills_root: Path
    scenarios_root: Path
    state_dir: Path
    projects_root: Path | None = None
    use_metadata_projection: bool = False

    @classmethod
    def from_context(cls) -> "BuilderProjectCatalogService":
        ctx = get_ctx()
        projects_root = None
        try:
            projects_root = Path(ctx.paths.dev_projects_dir()).resolve()
        except Exception:
            projects_root = Path(ctx.paths.dev_dir()).resolve() / "projects"
        return cls(
            skills_root=Path(ctx.paths.dev_skills_dir()).resolve(),
            scenarios_root=Path(ctx.paths.dev_scenarios_dir()).resolve(),
            state_dir=current_state_dir(),
            projects_root=projects_root,
            use_metadata_projection=True,
        )

    def _metadata_roots(self) -> list[Path]:
        return [root for root in (self.projects_root, self.scenarios_root, self.skills_root) if root is not None]

    def _metadata_scope(self) -> str:
        return hashlib.sha256(json.dumps([file_key(root) for root in self._metadata_roots()]).encode()).hexdigest()

    def _metadata_key(self) -> str:
        return str(self.state_dir) + ":" + self._metadata_scope()

    def refresh_file_metadata(self) -> dict:
        key = self._metadata_key()
        with _MANIFEST_HEADER_CACHE_LOCK:
            existing = _METADATA_INFLIGHT.get(key)
            if existing is None:
                existing = Future()
                _METADATA_INFLIGHT[key] = existing
                leader = True
            else:
                leader = False
        if not leader:
            return existing.result()
        try:
            result = self._refresh_file_metadata()
            existing.set_result(result)
            return result
        except BaseException as exc:
            existing.set_exception(exc)
            raise
        finally:
            with _MANIFEST_HEADER_CACHE_LOCK:
                if _METADATA_INFLIGHT.get(key) is existing:
                    _METADATA_INFLIGHT.pop(key, None)

    def _refresh_file_metadata(self) -> dict:
        started = time.time()
        roots = self._metadata_roots()
        scope = self._metadata_scope()
        store = CatalogFileMetadata(self.state_dir)
        store.register_scope(scope, roots)
        sources: set[Path] = set()
        if self.projects_root and self.projects_root.is_dir():
            with self._project_registry(self.projects_root) as projects:
                for root, _, manifest in projects:
                    sources.add(root)
                    components = manifest.get("components") or {}
                    for component in components.get("owned") or []:
                        kind, _, token = str(component.get("ref") or "").partition(":")
                        if kind in {"scenario", "skill"} and token and token not in {".", ".."} and not any(c in token for c in ("/", "\\", ":")):
                            sources.add((self.scenarios_root if kind == "scenario" else self.skills_root) / token)
        records = []
        for root in sources:
            path = root / "prompt_state.json"
            summary, signature = _observe_prompt_summary(path)
            records.append((file_key(path), summary, signature))
        store.replace_snapshot(scope, roots, records, started_at=started)
        key = self._metadata_key()
        with _MANIFEST_HEADER_CACHE_LOCK:
            _METADATA_READY[key] = True
            _METADATA_READY.move_to_end(key)
            while len(_METADATA_READY) > 64:
                removed, _ = _METADATA_READY.popitem(last=False)
                _METADATA_LAST_ATTEMPT.pop(removed, None)
        return {"status": "ready", "file_total": len(records), "validated_at": started,
                "duration_ms": round((time.time()-started)*1000, 3)}

    @contextmanager
    def _projected_file_metadata(self):
        if not self.use_metadata_projection:
            yield None, {}
            return
        key = self._metadata_key()
        with _MANIFEST_HEADER_CACHE_LOCK:
            ready = key in _METADATA_READY
        if ready:
            with CatalogFileMetadata(self.state_dir).read_entries(self._metadata_scope()) as (lookup, stamp):
                if stamp and stamp > 0:
                    yield lookup, {
                        "metadata_source": "core_sqlite", "metadata_validated_at": stamp,
                        "metadata_refresh_pending": False,
                        "metadata_status": "stale" if time.time()-stamp > 30 else "ready",
                    }
                    return
            with _MANIFEST_HEADER_CACHE_LOCK:
                _METADATA_READY.pop(key, None)
        # A prior process's snapshot is not current evidence. Read the actual
        # source only for the rows requested by this catalog query. Do not
        # synchronously qualify every project's legacy file metadata before
        # reading the actual adopted workflow owners and requested rows.
        yield None, {"metadata_source": "native_source", "metadata_validated_at": None,
                     "metadata_refresh_pending": False, "metadata_status": "source_current"}

    def _schedule_metadata_refresh_after_query(self, observation: dict) -> dict:
        if not observation:
            return observation
        key = self._metadata_key()
        scope = self._metadata_scope()
        stamp = observation.get("metadata_validated_at")
        native = observation.get("metadata_source") == "native_source"
        with _MANIFEST_HEADER_CACHE_LOCK:
            due = (native and key not in _METADATA_READY) or (stamp is not None and time.time()-stamp > 15)
            pending = key in _METADATA_REFRESHING or key in _METADATA_INFLIGHT
            submit = (due and not pending and time.monotonic()-_METADATA_LAST_ATTEMPT.get(key, 0) > 15
                      and len(_METADATA_REFRESHING) < 64)
            if submit:
                _METADATA_REFRESHING.add(key)
                _METADATA_LAST_ATTEMPT[key] = time.monotonic()
                pending = True
                if len(_METADATA_LAST_ATTEMPT) > 128:
                    idle = set(_METADATA_LAST_ATTEMPT) - _METADATA_REFRESHING - set(_METADATA_INFLIGHT)
                    if idle:
                        _METADATA_LAST_ATTEMPT.pop(min(idle, key=_METADATA_LAST_ATTEMPT.get), None)
        if submit:
            def refresh():
                from adaos.services.runtime_lifecycle import admit_runtime_work
                try:
                    # Optional source preparation is deferrable. A busy
                    # workstation still gets the exact requested native rows.
                    with admit_runtime_work("builder.catalog_metadata", scope, state_dir=self.state_dir) as admitted:
                        if admitted:
                            # An explicit startup prewarm may have finished
                            # after this cold query scheduled its optional work.
                            with _MANIFEST_HEADER_CACHE_LOCK:
                                if native and key in _METADATA_READY and key not in _METADATA_INFLIGHT:
                                    return
                            self.refresh_file_metadata()
                except Exception:
                    _log.warning("catalog metadata reconciliation failed", exc_info=True)
                finally:
                    with _MANIFEST_HEADER_CACHE_LOCK:
                        _METADATA_REFRESHING.discard(key)
            try:
                _METADATA_EXECUTOR.submit(refresh)
            except RuntimeError:
                with _MANIFEST_HEADER_CACHE_LOCK:
                    _METADATA_REFRESHING.discard(key)
                pending = False
            else:
                with _MANIFEST_HEADER_CACHE_LOCK:
                    pending = key in _METADATA_REFRESHING or key in _METADATA_INFLIGHT
        return {
            **observation, "metadata_refresh_pending": pending,
            "metadata_status": "refreshing" if pending and not native else observation["metadata_status"],
        }

    def _preview_webspace_id(self, source_webspace_id: str | None) -> str:
        binding = _read_mapping(self._binding_path(source_webspace_id))
        return str(binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or "").strip()

    def _binding_path(self, source_webspace_id: str | None) -> Path:
        source = safe_source_webspace_id(source_webspace_id)
        return self.state_dir / "builder" / "workbench" / "bindings" / f"{source}.json"

    @contextmanager
    def _project_registry(self, parent: Path, *, query: str = "", batch_size: int = 100):
        registry = ApplicationRegistryProjection(self.state_dir)
        if not registry.development_projects_ready(parent, require_trusted_runtime_start=True):
            startup_trust = registry.runtime_start_snapshot_trust_state()
            registry.rebuild_development_projects(
                parent,
                parser=project_compositions._parse_project,
                schema_bytes=project_compositions._schema_path().read_bytes(),
                allow_reuse=bool(startup_trust.get("trusted_snapshot")),
            )
        with closing(registry.iter_development_catalog_candidates(query=query, batch_size=batch_size)) as rows:
            roots = ((Path(str(item.get("source_path") or parent / str(item.get("id") or ""))), item) for item in rows)
            yield ((root, root / "project.yaml", item) for root, item in roots)

    def list_projects(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 200,
        selected_object_type: str | None = None,
        selected_object_id: str | None = None,
        webspace_id: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        started = time.perf_counter()
        work = {"candidates": 0, "native_summaries": 0, "projected_summaries": 0, "adopted_summaries": 0}
        registry_prepare_ms = 0.0
        requested_kind = _kind(kind)
        kinds = [requested_kind] if requested_kind else ["project", "scenario", "skill"]
        bounded_limit = max(1, min(int(limit), 5000))
        needle = str(query or "").strip().casefold()
        selected_kind = _kind(selected_object_type)
        selected_id = str(selected_object_id or "").strip()

        preview_id = self._preview_webspace_id(webspace_id)
        with ExitStack() as observations:
            metadata_started = time.perf_counter()
            file_metadata, metadata_observation = (
                observations.enter_context(self._projected_file_metadata())
                if requested_kind in {"", "project"}
                else (None, {})
            )
            metadata_ms = (time.perf_counter() - metadata_started) * 1000
            from .workflow_authority import WorkflowAuthority

            read_authority = WorkflowAuthority(self.state_dir).catalog_reader()

            def summary(root: Path, object_type: str, object_id: str) -> dict:
                # DEV-file metadata/cache is a projection of the old location, not
                # authority for adopted projects or their owned components. Do not
                # hydrate the full workflow/portfolio just to read these fields.
                selected = read_authority(f"{object_type}:{object_id}")
                if selected is not None:
                    work["adopted_summaries"] += 1
                    return {
                        "archived": bool(selected.get("archived")),
                        "updated_at": str(selected.get("updated_at") or "").strip() or None,
                        "builder_llm_model": selected.get("builder_llm_model"),
                    }
                if file_metadata is not None:
                    cached = file_metadata(file_key(root / "prompt_state.json"))
                    if cached is not None:
                        work["projected_summaries"] += 1
                        return cached
                work["native_summaries"] += 1
                return _prompt_summary(root)

            items: list[dict[str, Any]] = []
            component_activity: dict[str, Any] = {}
            for current_kind in kinds:
                if current_kind == "project":
                    parent = self.projects_root
                elif current_kind == "scenario":
                    parent = self.scenarios_root
                else:
                    parent = self.skills_root
                if parent is None:
                    continue
                if not parent.is_dir():
                    continue
                if current_kind == "project":
                    registry_started = time.perf_counter()
                    roots = observations.enter_context(self._project_registry(
                        parent, query=needle, batch_size=bounded_limit - len(items),
                    ))
                    registry_prepare_ms += (time.perf_counter() - registry_started) * 1000
                else:
                    # Sorting needs the directory entries. Only read the
                    # manifests consumed by the filtered, bounded result.
                    roots = (
                        (entry, *_manifest(entry, current_kind))
                        for entry in sorted(
                            (entry for entry in parent.iterdir() if entry.is_dir() and not entry.name.startswith((".", "_"))),
                            key=lambda entry: entry.name.casefold(),
                        )
                    )
                for root, manifest_path, manifest in roots:
                    work["candidates"] += 1
                    project_id = str(manifest.get("id") or manifest.get("name") or root.name).strip()
                    if not project_id or project_id.startswith((".", "_")):
                        continue
                    catalog = manifest.get("catalog") if isinstance(manifest.get("catalog"), Mapping) else {}
                    title = str(
                        catalog.get("title")
                        or manifest.get("title")
                        or manifest.get("name")
                        or project_id
                    ).strip() or project_id
                    title_i18n = catalog.get("title_i18n") or manifest.get("title_i18n")
                    description = str(
                        catalog.get("description") or manifest.get("description") or ""
                    ).strip()
                    description_i18n = catalog.get("description_i18n") or manifest.get("description_i18n")
                    if needle and needle not in f"{project_id} {title} {description}".casefold():
                        continue
                    state = summary(root, current_kind, project_id)
                    current = current_kind == selected_kind and project_id == selected_id
                    archived = bool(state["archived"])
                    if archived and not include_archived:
                        continue
                    version = str(manifest.get("version") or "DEV")
                    components = manifest.get("components") if isinstance(manifest.get("components"), Mapping) else {}
                    owned = [
                        dict(item)
                        for item in components.get("owned") or []
                        if isinstance(item, Mapping)
                    ]
                    dependencies = [
                        dict(item)
                        for item in components.get("dependencies") or []
                        if isinstance(item, Mapping)
                    ]
                    activity = [state["updated_at"], manifest.get("created_at")]
                    if current_kind == "project":
                        # One governed catalog read owns this bounded batch. Avoid
                        # re-entering the authoring SDK/access check for every
                        # component in the application's row-formatting loop.
                        for component in owned:
                            ref = str(component.get("ref") or "")
                            component_kind, _, component_id = ref.partition(":")
                            if component_kind not in {"scenario", "skill"} or not component_id or any(separator in component_id for separator in ("/", "\\", ":")) or component_id in {".", ".."}:
                                continue
                            if ref not in component_activity:
                                parent_root = self.scenarios_root if component_kind == "scenario" else self.skills_root
                                component_activity[ref] = summary(parent_root / component_id, component_kind, component_id)["updated_at"]
                            activity.append(component_activity[ref])
                    primary = next(
                        (item for item in owned if str(item.get("role") or "") == "primary"),
                        owned[0] if owned else None,
                    )
                    dependency_refs = [
                        str(item.get("ref") or "").strip()
                        for item in dependencies
                        if str(item.get("ref") or "").strip()
                    ]
                    if current_kind != "project":
                        dependency_refs = list(manifest.get("depends") or [])
                    item = {
                        **metadata_observation,
                        "kind": current_kind,
                        "id": f"{current_kind}:{project_id}",
                        "object_type": current_kind,
                        "object_id": project_id,
                        "name": str(manifest.get("name") or project_id),
                        "title": title,
                        "description": description,
                        "subtitle": description or f"{current_kind} - {version}",
                        "type": (
                            "Project"
                            if current_kind == "project"
                            else "Scenario"
                            if current_kind == "scenario"
                            else "Skill"
                        ),
                        "type_i18n": {"key": f"builder.project_type.{current_kind}"},
                        "stage": "Archive" if archived else "Prototype",
                        "stage_i18n": {
                            "key": "builder.project_stage.archive" if archived else "builder.project_stage.prototype"
                        },
                        "version": version,
                        "stable": version or "-",
                        "space": preview_id,
                        "sync": "Current" if current else "Available in DEV",
                        "sync_i18n": {
                            "key": "builder.project_sync.current" if current else "builder.project_sync.available_dev"
                        },
                        "updated": (_latest_activity(activity) if current_kind == "project" else state["updated_at"]) or "DEV",
                        "current": current,
                        "archived": archived,
                        "builder_llm_model": state["builder_llm_model"],
                        "depends": dependency_refs,
                        "manifest": manifest_path.name if manifest_path else None,
                        "profiles": list(manifest.get("profiles") or []) if current_kind == "project" else [],
                        "primary_ref": (
                            str(primary.get("ref") or "").strip()
                            if isinstance(primary, Mapping)
                            else None
                        ),
                        "component_refs": [
                            str(item.get("ref") or "").strip()
                            for item in owned
                            if str(item.get("ref") or "").strip()
                        ],
                        "entrypoints": [
                            dict(item)
                            for item in manifest.get("entrypoints") or []
                            if isinstance(item, Mapping)
                        ]
                        if current_kind == "project"
                        else [],
                    }
                    if isinstance(title_i18n, Mapping):
                        item["title_i18n"] = dict(title_i18n)
                    if isinstance(description_i18n, Mapping):
                        item["description_i18n"] = dict(description_i18n)
                        item["subtitle_i18n"] = dict(description_i18n)
                    items.append(item)
                    if len(items) >= bounded_limit:
                        break
                if len(items) >= bounded_limit:
                    break

        # The native row observation is already complete. Prepare the optional
        # aggregate once, behind the background-work gate, not ahead of paint.
        total_ms = (time.perf_counter() - started) * 1000
        if metadata_observation and work["candidates"]:
            final_observation = self._schedule_metadata_refresh_after_query(metadata_observation)
            for item in items:
                item.update(final_observation)
        if total_ms >= 250:
            _log.warning(
                "builder project catalog read source=%s rows=%s work=%s total_ms=%.1f metadata_ms=%.1f registry_prepare_ms=%.1f",
                metadata_observation.get("metadata_source", "native"),
                len(items), work, total_ms, metadata_ms, registry_prepare_ms,
            )
        return items


__all__ = ["BuilderProjectCatalogService"]
