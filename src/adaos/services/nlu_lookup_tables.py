from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from adaos.services.agent_context import AgentContext, get_ctx

_log = logging.getLogger(__name__)

LOOKUP_NAMES = ("modal_id", "node_ref", "app_id", "scenario_id", "webspace_id", "skill_id")
DEFAULT_WEBSPACE_ID = "desktop"
DEFAULT_DESKTOP_SCENARIO_ID = "web_desktop"
DEFAULT_DESKTOP_MODAL_IDS = (
    "apps_catalog",
    "widgets_catalog",
    "nlu_teacher_modal",
    "workspace_manager",
    "notification_history",
)
DEFAULT_DESKTOP_APP_IDS = ("nlu_teacher_app",)

_BASELINE_BUCKET_CACHE_LOCK = threading.RLock()
_BASELINE_BUCKET_CACHE: dict[str, tuple[float, tuple[Any, ...], dict[str, dict[str, dict[str, Any]]]]] = {}
_BASELINE_BUCKET_CACHE_DIAGNOSTICS: dict[str, Any] = {
    "schema": "adaos.nlu_lookup_baseline_cache.v1",
    "hit_total": 0,
    "miss_total": 0,
    "build_total": 0,
    "invalidation_total": 0,
    "last_build_ms": None,
    "last_invalidation_reason": None,
    "last_invalidation_at": None,
}
_SOURCE_DOCUMENT_CACHE_LOCK = threading.RLock()
_SOURCE_DOCUMENT_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], Any]] = {}
_SOURCE_DOCUMENT_CACHE_MAX = 4096


def _baseline_bucket_cache_ttl_s() -> float:
    try:
        return max(0.0, float(os.getenv("ADAOS_NLU_LOOKUP_BASELINE_CACHE_TTL_S", "300") or "300"))
    except Exception:
        return 300.0


def _hash_payload(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _load_yaml_document(text: str) -> Any:
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    return yaml.load(text, Loader=loader)


def _path_from_ctx(ctx: AgentContext, name: str) -> Path | None:
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return None
    value = getattr(paths, name, None)
    if callable(value):
        try:
            value = value()
        except Exception:
            return None
    if not value:
        return None
    return Path(value)


def _package_workspace_dir(ctx: AgentContext) -> Path | None:
    paths = getattr(ctx, "paths", None)
    package_dir = getattr(paths, "package_dir", None)
    if callable(package_dir):
        try:
            package_dir = package_dir()
        except Exception:
            package_dir = None
    if not package_dir:
        return None
    workspace = Path(package_dir) / ".adaos" / "workspace"
    return workspace if workspace.exists() else None


def _unique_paths(paths: Iterable[Path | None]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        if not path:
            continue
        resolved = str(Path(path).resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(Path(path))
    return out


def _read_cached_source_document(path: Path, *, source_type: str) -> Any:
    cache_key = (source_type, str(path.resolve()))
    stamp = _path_stamp(path)
    with _SOURCE_DOCUMENT_CACHE_LOCK:
        cached = _SOURCE_DOCUMENT_CACHE.get(cache_key)
        if cached is not None and cached[0] == stamp:
            return cached[1]

        try:
            text = path.read_text(encoding="utf-8")
            if source_type == "json":
                document = json.loads(text)
            else:
                document = _load_yaml_document(text) or {}
        except Exception:
            _log.debug("failed to read NLU lookup source %s", path, exc_info=True)
            document = None

        _SOURCE_DOCUMENT_CACHE[cache_key] = (stamp, document)
        while len(_SOURCE_DOCUMENT_CACHE) > _SOURCE_DOCUMENT_CACHE_MAX:
            _SOURCE_DOCUMENT_CACHE.pop(next(iter(_SOURCE_DOCUMENT_CACHE)))
        return document


def _read_json(path: Path) -> Any:
    return _read_cached_source_document(path, source_type="json")


def _read_yaml(path: Path) -> Any:
    return _read_cached_source_document(path, source_type="yaml")


def _path_stamp(path: Path) -> tuple[str, int, int] | tuple[str, str]:
    try:
        stat = path.stat()
        return (str(path.resolve()), int(stat.st_mtime_ns), int(stat.st_size))
    except Exception:
        return (str(path), "missing")


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _iter_mapping_values(value: Any) -> Iterable[tuple[str | None, Any]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
        return
    if isinstance(value, list):
        for item in value:
            if isinstance(item, Mapping):
                key = item.get("id")
                yield str(key) if key else None, item
            else:
                yield str(item), item


def _token(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _iter_alias_values(value: Any) -> Iterable[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        out: list[str] = []
        for key in ("aliases", "display_aliases", "displayAliases", "nlu_aliases", "synonyms"):
            out.extend(_iter_alias_values(value.get(key)))
        return out
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _iter_item_aliases(item_map: Mapping[str, Any]) -> Iterable[str]:
    fields = (
        "aliases",
        "display_aliases",
        "displayAliases",
        "nlu_aliases",
        "nluAliases",
        "labels",
        "synonyms",
    )
    for field in fields:
        yield from _iter_alias_values(item_map.get(field))

    nlu = _as_mapping(item_map.get("nlu"))
    for field in fields:
        yield from _iter_alias_values(nlu.get(field))

    hints = _as_mapping(item_map.get("llm_hints")) or _as_mapping(nlu.get("llm_hints"))
    for field in fields:
        yield from _iter_alias_values(hints.get(field))


def _add(buckets: dict[str, dict[str, dict[str, Any]]], lookup: str, value: Any, *, source: str, label: Any = None) -> None:
    token = _token(value)
    if not token:
        return
    bucket = buckets.setdefault(lookup, {})
    current = bucket.setdefault(token, {"value": token, "sources": []})
    if source and source not in current["sources"]:
        current["sources"].append(source)
    label_token = _token(label)
    if label_token and label_token != token:
        current.setdefault("labels", [])
        if label_token not in current["labels"]:
            current["labels"].append(label_token)


def _add_app_entry(buckets: dict[str, dict[str, dict[str, Any]]], key: str | None, item: Any, *, source: str) -> None:
    item_map = _as_mapping(item)
    app_id = key or item_map.get("id") or item_map.get("app_id")
    title = item_map.get("title") or item_map.get("name")
    _add(buckets, "app_id", app_id, source=source, label=title)
    for alias in _iter_item_aliases(item_map):
        _add(buckets, "app_id", app_id, source=f"{source}.aliases", label=alias)
    for field in ("launchModal", "launch_modal", "modal_id", "modalId"):
        if item_map.get(field):
            modal_id = item_map.get(field)
            _add(buckets, "modal_id", modal_id, source=f"{source}.{field}", label=title)
            for alias in _iter_item_aliases(item_map):
                _add(buckets, "modal_id", modal_id, source=f"{source}.{field}.aliases", label=alias)


def _add_modal_entry(buckets: dict[str, dict[str, dict[str, Any]]], key: str | None, item: Any, *, source: str) -> None:
    item_map = _as_mapping(item)
    modal_id = key or item_map.get("id") or item_map.get("modal_id")
    _add(buckets, "modal_id", modal_id, source=source, label=item_map.get("title") or item_map.get("name"))
    for alias in _iter_item_aliases(item_map):
        _add(buckets, "modal_id", modal_id, source=f"{source}.aliases", label=alias)


def _add_skill_entry(buckets: dict[str, dict[str, dict[str, Any]]], key: str | None, item: Any, *, source: str) -> None:
    item_map = _as_mapping(item)
    skill_id = key or item_map.get("id") or item_map.get("skill_id") or item_map.get("name")
    label = item_map.get("title") or item_map.get("display_name") or item_map.get("label") or item_map.get("name")
    _add(buckets, "skill_id", skill_id, source=source, label=label)
    for alias in _iter_item_aliases(item_map):
        _add(buckets, "skill_id", skill_id, source=f"{source}.aliases", label=alias)


def _collect_nlu_hint_aliases(
    buckets: dict[str, dict[str, dict[str, Any]]],
    doc: Mapping[str, Any],
    *,
    source: str,
) -> None:
    """
    Collect explicit LLM/NLU aliases published by skill/scenario manifests.

    Supported compact forms:
      nlu.llm_hints.aliases.modal_id.<canonical>: [aliases...]
      nlu.llm_hints.entities: [{lookup, value, aliases}]
    """
    containers = [
        _as_mapping(doc.get("llm_hints")),
        _as_mapping(_as_mapping(doc.get("nlu")).get("llm_hints")),
    ]
    for container in containers:
        aliases = _as_mapping(container.get("aliases"))
        for lookup, by_value in aliases.items():
            lookup_name = str(lookup or "").strip()
            if lookup_name not in LOOKUP_NAMES:
                continue
            if isinstance(by_value, Mapping):
                for canonical, raw_aliases in by_value.items():
                    _add(buckets, lookup_name, canonical, source=f"{source}.nlu.llm_hints.aliases")
                    for alias in _iter_alias_values(raw_aliases):
                        _add(
                            buckets,
                            lookup_name,
                            canonical,
                            source=f"{source}.nlu.llm_hints.aliases",
                            label=alias,
                        )

        entities = container.get("entities")
        if isinstance(entities, Iterable) and not isinstance(entities, (str, bytes, bytearray, Mapping)):
            for item in entities:
                item_map = _as_mapping(item)
                lookup_name = str(item_map.get("lookup") or item_map.get("type") or "").strip()
                canonical = item_map.get("value") or item_map.get("id") or item_map.get("canonical")
                if lookup_name not in LOOKUP_NAMES or canonical is None:
                    continue
                _add(buckets, lookup_name, canonical, source=f"{source}.nlu.llm_hints.entities")
                for alias in _iter_alias_values(item_map.get("aliases")):
                    _add(
                        buckets,
                        lookup_name,
                        canonical,
                        source=f"{source}.nlu.llm_hints.entities.aliases",
                        label=alias,
                    )


def _collect_from_manifest(
    buckets: dict[str, dict[str, dict[str, Any]]],
    doc: Mapping[str, Any],
    *,
    source: str,
    scenario_id: str | None = None,
) -> None:
    if scenario_id:
        _add(buckets, "scenario_id", scenario_id, source=source)
    if doc.get("id"):
        _add(buckets, "scenario_id", doc.get("id"), source=f"{source}.id")

    catalog = _as_mapping(doc.get("catalog"))
    for key, app in _iter_mapping_values(catalog.get("apps")):
        _add_app_entry(buckets, key, app, source=f"{source}.catalog.apps")

    apps = doc.get("apps")
    for key, app in _iter_mapping_values(apps):
        _add_app_entry(buckets, key, app, source=f"{source}.apps")

    registry = _as_mapping(doc.get("registry"))
    for key, modal in _iter_mapping_values(registry.get("modals")):
        _add_modal_entry(buckets, key, modal, source=f"{source}.registry.modals")

    ui = _as_mapping(doc.get("ui"))
    application = _as_mapping(ui.get("application"))
    for key, modal in _iter_mapping_values(application.get("modals")):
        _add_modal_entry(buckets, key, modal, source=f"{source}.ui.application.modals")

    data = _as_mapping(doc.get("data"))
    data_catalog = _as_mapping(data.get("catalog"))
    for key, app in _iter_mapping_values(data_catalog.get("apps")):
        _add_app_entry(buckets, key, app, source=f"{source}.data.catalog.apps")

    _collect_nlu_hint_aliases(buckets, doc, source=source)


def _collect_from_live_doc(buckets: dict[str, dict[str, dict[str, Any]]], ydoc: Any, *, source: str) -> None:
    from adaos.services.yjs.scenario_projection import effective_branch

    try:
        ui = ydoc.get_map("ui")
        application = _as_mapping(effective_branch(ydoc, "ui", "application"))
        for key, modal in _iter_mapping_values(application.get("modals")):
            _add_modal_entry(buckets, key, modal, source=f"{source}.ui.application.modals")
        _add(buckets, "scenario_id", ui.get("current_scenario"), source=f"{source}.ui.current_scenario")
    except Exception:
        _log.debug("failed to collect live NLU lookups from ui map", exc_info=True)

    try:
        merged = _as_mapping(effective_branch(ydoc, "registry", "merged"))
        for key, modal in _iter_mapping_values(merged.get("modals")):
            _add_modal_entry(buckets, key, modal, source=f"{source}.registry.merged.modals")
    except Exception:
        _log.debug("failed to collect live NLU lookups from registry map", exc_info=True)

    try:
        data = ydoc.get_map("data")
        catalog = _as_mapping(effective_branch(ydoc, "data", "catalog"))
        for key, app in _iter_mapping_values(catalog.get("apps")):
            _add_app_entry(buckets, key, app, source=f"{source}.data.catalog.apps")

        installed = _as_mapping(effective_branch(ydoc, "data", "installed"))
        for key, app in _iter_mapping_values(installed.get("apps")):
            app_value = (key or app.get("id")) if isinstance(app, Mapping) else (key or app)
            _add(buckets, "app_id", app_value, source=f"{source}.data.installed.apps")

        for key, node in _iter_mapping_values(data.get("nodes")):
            node_map = _as_mapping(node)
            _add(buckets, "node_ref", key or node_map.get("id"), source=f"{source}.data.nodes")
            for field in ("node_id", "id", "ref", "name", "label", "display_name"):
                _add(buckets, "node_ref", node_map.get(field), source=f"{source}.data.nodes.{field}")
    except Exception:
        _log.debug("failed to collect live NLU lookups from data map", exc_info=True)


def _collect_workspace_manifests(buckets: dict[str, dict[str, dict[str, Any]]], ctx: AgentContext) -> None:
    package_workspace = _package_workspace_dir(ctx)
    skill_roots = _unique_paths(
        [
            _path_from_ctx(ctx, "skills_dir"),
            package_workspace / "skills" if package_workspace else None,
        ]
    )
    for skills_dir in skill_roots:
        if not skills_dir.exists():
            continue
        for skill_dir in sorted(child for child in skills_dir.iterdir() if child.is_dir() and not child.name.startswith(".")):
            _add_skill_entry(buckets, skill_dir.name, {}, source=f"skill.{skill_dir.name}.dir")
            manifest_path = skill_dir / "skill.yaml"
            if manifest_path.exists():
                doc = _read_yaml(manifest_path)
                if isinstance(doc, Mapping):
                    _add_skill_entry(buckets, skill_dir.name, doc, source=f"skill.{skill_dir.name}.skill.yaml")
        for path in sorted(skills_dir.glob("*/webui.json")):
            doc = _read_json(path)
            if isinstance(doc, Mapping):
                _add_skill_entry(buckets, path.parent.name, doc, source=f"{path.parent.name}.webui")
                _collect_from_manifest(buckets, doc, source=path.parent.name)

    scenario_roots = _unique_paths(
        [
            _path_from_ctx(ctx, "scenarios_dir"),
            package_workspace / "scenarios" if package_workspace else None,
        ]
    )
    for scenarios_dir in scenario_roots:
        if not scenarios_dir.exists():
            continue
        for scenario_root in sorted(child for child in scenarios_dir.iterdir() if child.is_dir()):
            path = scenario_root / "scenario.yaml"
            if path.exists():
                doc = _read_yaml(path)
                if isinstance(doc, Mapping):
                    _collect_from_manifest(
                        buckets,
                        doc,
                        source=f"scenario.{scenario_root.name}",
                        scenario_id=scenario_root.name,
                    )
                _add(buckets, "scenario_id", scenario_root.name, source=f"scenario.{scenario_root.name}")


def _baseline_bucket_cache_stamp(ctx: AgentContext) -> tuple[Any, ...]:
    package_workspace = _package_workspace_dir(ctx)
    parts: list[Any] = []
    skill_roots = _unique_paths(
        [
            _path_from_ctx(ctx, "skills_dir"),
            package_workspace / "skills" if package_workspace else None,
        ]
    )
    for skills_dir in skill_roots:
        parts.append(("skills_dir", _path_stamp(skills_dir)))
        if not skills_dir.exists():
            continue
        try:
            skill_dirs = sorted(
                child for child in skills_dir.iterdir() if child.is_dir() and not child.name.startswith(".")
            )
        except Exception:
            skill_dirs = []
        for skill_dir in skill_dirs:
            parts.append(("skill", skill_dir.name, _path_stamp(skill_dir)))
            parts.append(("skill_yaml", _path_stamp(skill_dir / "skill.yaml")))
            parts.append(("webui", _path_stamp(skill_dir / "webui.json")))

    scenario_roots = _unique_paths(
        [
            _path_from_ctx(ctx, "scenarios_dir"),
            package_workspace / "scenarios" if package_workspace else None,
        ]
    )
    for scenarios_dir in scenario_roots:
        parts.append(("scenarios_dir", _path_stamp(scenarios_dir)))
        if not scenarios_dir.exists():
            continue
        try:
            scenario_dirs = sorted(child for child in scenarios_dir.iterdir() if child.is_dir())
        except Exception:
            scenario_dirs = []
        for scenario_root in scenario_dirs:
            parts.append(("scenario", scenario_root.name, _path_stamp(scenario_root)))
            parts.append(("scenario_yaml", scenario_root.name, _path_stamp(scenario_root / "scenario.yaml")))
    return tuple(parts)


def _baseline_bucket_cache_key(ctx: AgentContext) -> str:
    """Scope the fast baseline cache to the workspace that produced it.

    Tests, embedded nodes, and multi-tenant processes can host more than one
    AgentContext in a process.  A single process-global ``baseline`` key made
    the first context's semantic registry leak into every later context for
    the cache TTL.  Paths are enough to identify the source set without the
    filesystem walk deliberately avoided on cache hits.
    """

    package_workspace = _package_workspace_dir(ctx)
    roots = _unique_paths(
        [
            _path_from_ctx(ctx, "skills_dir"),
            _path_from_ctx(ctx, "scenarios_dir"),
            package_workspace,
        ]
    )
    return "baseline:" + _hash_payload([str(path.resolve()) for path in roots])


def _collect_cached_baseline_buckets(ctx: AgentContext) -> dict[str, dict[str, dict[str, Any]]]:
    ttl_s = _baseline_bucket_cache_ttl_s()
    cache_key = _baseline_bucket_cache_key(ctx)
    now = time.monotonic()
    if ttl_s > 0:
        with _BASELINE_BUCKET_CACHE_LOCK:
            cached = _BASELINE_BUCKET_CACHE.get(cache_key)
            if cached is not None and cached[0] > now:
                _BASELINE_BUCKET_CACHE_DIAGNOSTICS["hit_total"] = int(
                    _BASELINE_BUCKET_CACHE_DIAGNOSTICS.get("hit_total") or 0
                ) + 1
                return deepcopy(cached[2])
            _BASELINE_BUCKET_CACHE_DIAGNOSTICS["miss_total"] = int(
                _BASELINE_BUCKET_CACHE_DIAGNOSTICS.get("miss_total") or 0
            ) + 1
    stamp = _baseline_bucket_cache_stamp(ctx)
    build_started = time.perf_counter()
    buckets = _empty_buckets()
    _collect_workspace_manifests(buckets, ctx)
    _collect_builtin_desktop_defaults(buckets)
    with _BASELINE_BUCKET_CACHE_LOCK:
        _BASELINE_BUCKET_CACHE_DIAGNOSTICS["build_total"] = int(
            _BASELINE_BUCKET_CACHE_DIAGNOSTICS.get("build_total") or 0
        ) + 1
        _BASELINE_BUCKET_CACHE_DIAGNOSTICS["last_build_ms"] = round(
            max(0.0, time.perf_counter() - build_started) * 1000.0,
            3,
        )
        if ttl_s > 0:
            _BASELINE_BUCKET_CACHE[cache_key] = (now + ttl_s, stamp, deepcopy(buckets))
    return buckets


def invalidate_desktop_lookup_baseline_cache(*, reason: str = "registry_changed") -> None:
    with _BASELINE_BUCKET_CACHE_LOCK:
        _BASELINE_BUCKET_CACHE.clear()
        _BASELINE_BUCKET_CACHE_DIAGNOSTICS["invalidation_total"] = int(
            _BASELINE_BUCKET_CACHE_DIAGNOSTICS.get("invalidation_total") or 0
        ) + 1
        _BASELINE_BUCKET_CACHE_DIAGNOSTICS["last_invalidation_reason"] = (
            str(reason or "registry_changed").strip() or "registry_changed"
        )
        _BASELINE_BUCKET_CACHE_DIAGNOSTICS["last_invalidation_at"] = time.time()


def desktop_lookup_cache_diagnostics_snapshot() -> dict[str, Any]:
    with _BASELINE_BUCKET_CACHE_LOCK:
        snapshot = dict(_BASELINE_BUCKET_CACHE_DIAGNOSTICS)
        cached_entries = tuple(_BASELINE_BUCKET_CACHE.values())
    snapshot["cached"] = bool(cached_entries)
    snapshot["expires_in_s"] = (
        round(
            max(0.0, max(float(entry[0]) for entry in cached_entries) - time.monotonic()),
            3,
        )
        if cached_entries
        else None
    )
    snapshot["workspace_count"] = len(cached_entries)
    snapshot["yaml_loader"] = (
        "CSafeLoader" if getattr(yaml, "CSafeLoader", None) is not None else "SafeLoader"
    )
    snapshot["cache_scope"] = "workspace_manifests_and_builtin_defaults"
    return snapshot


def _collect_node_refs(buckets: dict[str, dict[str, dict[str, Any]]], ctx: AgentContext) -> None:
    config = getattr(ctx, "config", None)
    for attr in ("node_id", "node_name", "node_ref"):
        _add(buckets, "node_ref", getattr(config, attr, None), source=f"config.{attr}")

    try:
        from adaos.services.registry.subnet_directory import get_directory

        directory = get_directory()
        for node in directory.list_known_nodes():
            node_map = node if isinstance(node, Mapping) else getattr(node, "__dict__", {})
            for field in ("node_id", "id", "ref", "name", "label", "display_name"):
                _add(buckets, "node_ref", node_map.get(field), source=f"subnet_directory.{field}")
            aliases = node_map.get("aliases")
            if isinstance(aliases, list):
                for alias in aliases:
                    _add(buckets, "node_ref", alias, source="subnet_directory.aliases")
    except Exception:
        _log.debug("failed to collect node refs from subnet directory", exc_info=True)


def _collect_builtin_desktop_defaults(buckets: dict[str, dict[str, dict[str, Any]]]) -> None:
    """
    Provide a tiny packaged fallback for empty workspaces.

    Runtime installs normally project these ids from workspace scenarios/skills
    or live YJS state. Tests and first-boot workspaces may not have those files
    yet, while baseline NLU examples still reference the default desktop ids.
    """
    _add(buckets, "scenario_id", DEFAULT_DESKTOP_SCENARIO_ID, source="builtin.default_desktop")
    for modal_id in DEFAULT_DESKTOP_MODAL_IDS:
        _add(buckets, "modal_id", modal_id, source="builtin.default_desktop.modals")
    for app_id in DEFAULT_DESKTOP_APP_IDS:
        _add(buckets, "app_id", app_id, source="builtin.default_desktop.apps")


def _finalize(buckets: dict[str, dict[str, dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in LOOKUP_NAMES}
    for name in LOOKUP_NAMES:
        items = []
        for value, meta in sorted(buckets.get(name, {}).items()):
            item = {"value": value, "sources": sorted(meta.get("sources") or [])}
            labels = sorted(meta.get("labels") or [])
            if labels:
                item["labels"] = labels
            items.append(item)
        out[name] = items
    return out


def _empty_buckets() -> dict[str, dict[str, dict[str, Any]]]:
    return {name: {} for name in LOOKUP_NAMES}


def _collect_baseline_buckets(ctx: AgentContext, *, webspace_id: str) -> dict[str, dict[str, dict[str, Any]]]:
    buckets = _collect_cached_baseline_buckets(ctx)
    _collect_node_refs(buckets, ctx)
    _add(buckets, "webspace_id", webspace_id, source="request.webspace_id")
    return buckets


def _payload_from_buckets(
    buckets: dict[str, dict[str, dict[str, Any]]],
    *,
    webspace_id: str,
    live_overlay: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    lookups = _finalize(buckets)
    summary = summarize_lookup_tables({"lookups": lookups})
    payload = {
        "ok": True,
        "webspace_id": webspace_id,
        "lookups": lookups,
        "summary": summary,
        "fingerprint": _hash_payload(summary),
    }
    if live_overlay is not None:
        payload["live_overlay"] = dict(live_overlay)
    return payload


def lookup_values(payload: Mapping[str, Any], lookup: str) -> list[str]:
    values = []
    lookups = payload.get("lookups") if isinstance(payload, Mapping) else None
    for item in (lookups or {}).get(lookup, []):
        if isinstance(item, Mapping) and item.get("value"):
            values.append(str(item["value"]))
    return values


def rasa_lookup_entries(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for name in LOOKUP_NAMES:
        values = lookup_values(payload, name)
        if values:
            entries.append({"lookup": name, "examples": "\n".join(f"- {value}" for value in values)})
    return entries


def summarize_lookup_tables(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for name in LOOKUP_NAMES:
        values = lookup_values(payload, name)
        summary.append({"lookup": name, "count": len(values), "hash": _hash_payload(values)})
    return summary


def collect_desktop_lookup_tables(
    ctx: AgentContext | None = None,
    *,
    webspace_id: str | None = None,
    include_live: bool = False,
) -> dict[str, Any]:
    ctx = ctx or get_ctx()
    ws_token = webspace_id if isinstance(webspace_id, str) else None
    ws = (ws_token or DEFAULT_WEBSPACE_ID).strip() or DEFAULT_WEBSPACE_ID
    buckets = _collect_baseline_buckets(ctx, webspace_id=ws)

    live_overlay = {"attempted": False, "ok": False}
    if include_live:
        live_overlay["attempted"] = True
        try:
            from adaos.services.yjs.doc import get_ydoc

            with get_ydoc(ws, read_only=True, load_mark_roots=["ui", "registry", "data"]) as ydoc:
                _collect_from_live_doc(buckets, ydoc, source="ydoc")
            live_overlay["ok"] = True
        except Exception as exc:
            live_overlay["error"] = str(exc)
            _log.debug("failed to collect sync live NLU lookups webspace=%s", ws, exc_info=True)

    return _payload_from_buckets(
        buckets,
        webspace_id=ws,
        live_overlay=live_overlay if include_live else None,
    )


async def collect_desktop_lookup_tables_async(
    ctx: AgentContext | None = None,
    *,
    webspace_id: str | None = None,
    include_live: bool = True,
) -> dict[str, Any]:
    ctx = ctx or get_ctx()
    ws_token = webspace_id if isinstance(webspace_id, str) else None
    ws = (ws_token or DEFAULT_WEBSPACE_ID).strip() or DEFAULT_WEBSPACE_ID
    buckets = _collect_baseline_buckets(ctx, webspace_id=ws)

    live_overlay = {"attempted": False, "ok": False}
    if include_live:
        live_overlay["attempted"] = True
        try:
            from adaos.services.yjs.doc import async_get_ydoc

            async with async_get_ydoc(
                ws,
                read_only=True,
                prefer_live_room=True,
                load_mark_roots=["ui", "registry", "data"],
            ) as ydoc:
                _collect_from_live_doc(buckets, ydoc, source="ydoc")
            live_overlay["ok"] = True
        except Exception as exc:
            live_overlay["error"] = str(exc)
            _log.debug("failed to collect async live NLU lookups webspace=%s", ws, exc_info=True)

    return _payload_from_buckets(
        buckets,
        webspace_id=ws,
        live_overlay=live_overlay if include_live else None,
    )
