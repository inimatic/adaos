from __future__ import annotations

import json
import logging
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

from adaos.domain.artifact_release import sha256_digest
from adaos.services.artifact_pipeline.storage import atomic_json_file_identity
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment, SkillSlotPaths
from .cache import MEMBER_SKILL_DECLARATIONS_PREFIX


def _file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        return atomic_json_file_identity(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True, slots=True)
class WebspaceSkillCatalogOperations:
    apply_node_context_to_ui: Any
    apply_webui_load_hint: Any
    cache_state: Any
    catalog_entry_is_foreign_relay: Any
    clone_json_like: Any
    coerce_dict: Any
    detached_member_node_ids: Any
    fingerprint_json_like: Any
    get_local_skill_capacity: Any
    load_config: Any
    local_node_id: Any
    logger: Any
    looks_like_skill_ui_interface: Any
    mark_modal_def: Any
    member_device_inventory_display_map: Any
    node_scope_data_path: Any
    node_scoped_catalog_id: Any
    node_scoped_data_path_node_id: Any
    node_scoped_modal_ids: Any
    normalize_webio_receiver: Any
    normalize_webui_modal_def: Any
    remote_member_node_display: Any
    scenario_exists_for_switch: Any
    scope_remote_catalog_entry_id: Any
    skill_decls_cache_ttl_s: Any


class WebspaceSkillCatalogService:
    @staticmethod
    def _with_current_component_updates(
        operations: WebspaceSkillCatalogOperations,
        declarations: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Hydrate local UI sources once from the existing notice owner.

        The reusable source caches contain declarations, not notice history.
        Selected shared providers are hydrated by the room-specific resolver,
        and member declarations retain their own provenance. This helper
        preserves the legacy unscoped local-skill notice selection; it does
        not turn that metadata into runtime admission evidence.
        """
        refs = {
            ("skill", str(decl["skill"]))
            for decl in declarations
            if decl.get("skill") and decl.get("source_authority")
            and decl["source_authority"] != "selected_shared_application"
        }
        if not refs:
            return declarations
        try:
            from adaos.services.component_updates import ComponentUpdateService

            notices = ComponentUpdateService().current_component_metadata_batch(refs)
        except Exception:
            operations.logger.debug("failed to project local skill component updates", exc_info=True)
            return declarations
        if not notices:
            return declarations
        return [
            {**decl, "component_update": notices[("skill", str(decl["skill"]))]}
            if decl.get("source_authority") and decl["source_authority"] != "selected_shared_application"
            and ("skill", str(decl.get("skill"))) in notices
            else decl
            for decl in declarations
        ]

    @staticmethod
    def _manifest_projection_metadata(path: Path) -> tuple[str, str]:
        """Read the two UI projection fields without parsing a whole manifest.

        Skill manifests can contain hundreds of tool schemas.  Full PyYAML
        parsing for every active skill used to consume most of the first
        materialization budget even though catalog projection only needs two
        top-level scalar fields.  Tool/runtime validation still parses the
        canonical manifest on its governed path; this bounded reader is only
        for desktop catalog metadata.
        """

        version = ""
        ui_owner = ""
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                for raw_line in handle:
                    if not raw_line or raw_line[0].isspace() or ":" not in raw_line:
                        continue
                    key, raw_value = raw_line.split(":", 1)
                    token = key.strip()
                    if token not in {"version", "webui_owner", "ui_owner"}:
                        continue
                    value = raw_value.strip()
                    if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
                        value = value[1:-1]
                    else:
                        value = value.split(" #", 1)[0].strip()
                    if token == "version":
                        version = value
                    elif value.lower() in {"shared", "node"}:
                        ui_owner = value.lower()
                    if version and ui_owner:
                        break
        except OSError:
            return "", ""
        return version, ui_owner

    @staticmethod
    @lru_cache(maxsize=512)
    def _resolve_runtime_slot_source(
        slot_paths: SkillSlotPaths, source_stamp: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        slot_root = slot_paths.root.resolve()
        skill_dir = (slot_paths.src_dir / "skills" / slot_paths.skill_name).resolve()
        if skill_dir != slot_root and slot_root not in skill_dir.parents:
            return None
        resolved_manifest = slot_paths.resolved_manifest.resolve()
        if not skill_dir.is_dir() or not resolved_manifest.is_file():
            return None
        source_manifest = skill_dir / "skill.yaml"
        return {
            "skill_dir": skill_dir,
            "manifest_path": source_manifest if source_manifest.is_file() else resolved_manifest,
            "resolved_manifest": resolved_manifest,
            "version": slot_paths.version,
            "slot": slot_paths.slot,
            "source_stamp": source_stamp,
        }

    @staticmethod
    def _active_runtime_source(
        paths: Any, skill_name: str, *, skills_root: Path | None = None,
    ) -> dict[str, Any] | None:
        """Resolve declarations from the same immutable slot that runs the skill."""

        try:
            if skills_root is None:
                skills_root = Path(paths.skills_dir()).expanduser().resolve()
            environment = SkillRuntimeEnvironment(
                skills_root=skills_root,
                skill_name=skill_name,
            )
            version = str(environment.resolve_active_version() or "").strip()
            if not version:
                return None
            slot = str(environment.read_active_slot(version) or "").strip().upper()
            if slot not in {"A", "B"}:
                return None
            slot_paths = environment.build_slot_paths(version, slot)
            skill_dir = slot_paths.src_dir / "skills" / skill_name
            # Always check the owner's markers. Reuse the physical paths and
            # declarations only while the selected slot and its files match.
            source_stamp = tuple(
                _file_identity(path)
                for path in (slot_paths.root, skill_dir, slot_paths.resolved_manifest,
                             skill_dir / "skill.yaml", skill_dir / "webui.json")
            )
            return WebspaceSkillCatalogService._resolve_runtime_slot_source(slot_paths, source_stamp)
        except (OSError, RuntimeError, ValueError):
            return None

    def load_webui(
        self,
        runtime: Any,
        operations: WebspaceSkillCatalogOperations,
        skill_name: str,
        space: str,
        *,
        log_missing: bool = False,
        root_override: Path | None = None,
        source_authority_override: str | None = None,
        include_component_updates: bool = True,
        runtime_sources: Mapping[str, dict[str, Any] | None] | None = None,
    ) -> dict[str, Any] | None:
        paths = runtime.ctx.paths
        base = (
            Path(root_override).expanduser().resolve()
            if root_override is not None
            else paths.dev_skills_dir()
            if space == "dev"
            else paths.skills_dir()
        )
        skill_dir = Path(base) / skill_name
        manifest_path = skill_dir / "skill.yaml"
        source_authority = str(source_authority_override or "").strip() or (
            "dev_workspace" if space == "dev" else "workspace_source"
        )
        runtime_source = None
        if space != "dev" and root_override is None:
            runtime_source = (
                runtime_sources[skill_name] if runtime_sources is not None and skill_name in runtime_sources
                else self._active_runtime_source(paths, skill_name)
            )
        if runtime_source is not None:
            skill_dir = Path(runtime_source["skill_dir"])
            manifest_path = Path(runtime_source["manifest_path"])
            source_authority = "active_runtime_slot"

        path = skill_dir / "webui.json"
        if not path.exists() and runtime_source is None and root_override is None:
            try:
                repo_root_attr = getattr(paths, "repo_root", None)
                repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
                if repo_root:
                    fallback_dir = (
                        Path(repo_root).expanduser().resolve() / ".adaos" / "workspace" / "skills" / skill_name
                    )
                    fallback = fallback_dir / "webui.json"
                    if fallback.exists():
                        path = fallback
                        manifest_path = fallback_dir / "skill.yaml"
                        source_authority = "repo_workspace_fallback"
            except Exception:
                pass
        if not path.exists():
            operations.cache_state.discard_webui_declaration(str(path))
            if log_missing and operations.logger.isEnabledFor(logging.DEBUG):
                stack = " <- ".join(
                    f"{Path(frame.filename).name}:{frame.name}:{frame.lineno}"
                    for frame in traceback.extract_stack(limit=8)[:-1]
                )
                operations.logger.debug("webui.json missing for %s (%s) caller=%s", skill_name, space, stack)
            return {}
        cache_key = str(path if runtime_source is not None else path.resolve())
        def observed(payload: dict[str, Any]) -> dict[str, Any]:
            if not include_component_updates or source_authority == "selected_shared_application":
                return payload
            return self._with_current_component_updates(operations, [payload])[0]

        try:
            stamp = (
                (source_authority, runtime_source["source_stamp"])
                if runtime_source is not None else
                (source_authority, _file_identity(path), str(manifest_path), _file_identity(manifest_path))
            )
        except OSError:
            stamp = None
        if stamp is not None:
            cached = operations.cache_state.get_webui_declaration(cache_key)
            if cached is not None and cached[0] == stamp:
                return observed(cached[1])
        try:
            # Accept UTF-8 with BOM produced by some Windows/PowerShell editors.
            ui_source = path.read_bytes()
            raw = json.loads(ui_source.decode("utf-8-sig"))
        except Exception as exc:
            operations.logger.warning("failed to read webui.json for %s: %s", skill_name, exc)
            if stamp is not None:
                operations.cache_state.put_webui_declaration(cache_key, stamp, {})
            return {}
        if not isinstance(raw, dict):
            operations.logger.warning("webui.json must be an object for %s", skill_name)
            if stamp is not None:
                operations.cache_state.put_webui_declaration(cache_key, stamp, {})
            return {}

        catalog = raw.get("catalog") or {}
        apps = raw.get("apps") or catalog.get("apps") or []
        widgets = raw.get("widgets") or catalog.get("widgets") or []
        resources = raw.get("resources") or catalog.get("resources") or {}
        ui_interface = raw.get("interface") or raw.get("uiInterface") or {}
        registry = raw.get("registry") or {}
        reg_modals_raw = registry.get("modals") or {}
        reg_widgets_raw = registry.get("widgets") or {}
        ydoc_defaults = raw.get("ydoc_defaults") or {}
        raw_contrib = raw.get("contributions") or []
        contributions = [c for c in raw_contrib if isinstance(c, dict)]
        webio_raw = raw.get("webio") or {}
        webio_receivers_raw = webio_raw.get("receivers") if isinstance(webio_raw, dict) else {}
        ui_owner = "shared" if skill_name == "web_desktop_skill" else "node"
        manifest_version = ""
        if manifest_path.exists():
            manifest_version, owner_token = self._manifest_projection_metadata(manifest_path)
            if owner_token:
                ui_owner = owner_token

        payload = {
            "skill": skill_name,
            "ui_source_digest": sha256_digest(ui_source),
            "space": space,
            "source_path": str(path.parent.resolve()),
            "source_authority": source_authority,
            "node_id": operations.local_node_id(),
            "ui_owner": ui_owner,
            "apps": [operations.apply_webui_load_hint(it) for it in apps if isinstance(it, dict)],
            "widgets": [operations.apply_webui_load_hint(it) for it in widgets if isinstance(it, dict)],
            "resources": operations.coerce_dict(resources),
            "interface": operations.coerce_dict(ui_interface),
            "registry": {
                "modals": (
                    {str(k): operations.normalize_webui_modal_def(v) for k, v in reg_modals_raw.items()}
                    if isinstance(reg_modals_raw, dict)
                    else [str(x) for x in reg_modals_raw if isinstance(x, (str, int))]
                ),
                "widgets": (
                    {str(k): operations.apply_webui_load_hint(v) for k, v in reg_widgets_raw.items()}
                    if isinstance(reg_widgets_raw, dict)
                    else [str(x) for x in reg_widgets_raw if isinstance(x, (str, int))]
                ),
            },
            "ydoc_defaults": ydoc_defaults if isinstance(ydoc_defaults, dict) else {},
            "contributions": contributions,
            "webio": {
                "receivers": (
                    {str(k): operations.normalize_webio_receiver(v) for k, v in webio_receivers_raw.items() if str(k).strip()}
                    if isinstance(webio_receivers_raw, dict)
                    else {}
                ),
            },
        }
        version = str((runtime_source or {}).get("version") or manifest_version).strip()
        if version:
            payload["version"] = version
        if runtime_source is not None:
            payload["runtime_version"] = str(runtime_source["version"])
            payload["runtime_slot"] = str(runtime_source["slot"])
            payload["resolved_manifest"] = str(runtime_source["resolved_manifest"])
        if stamp is not None:
            operations.cache_state.put_webui_declaration(cache_key, stamp, payload)
        return observed(payload)

    def collect_skill_decls_from_root(
        self,
        runtime: Any,
        operations: WebspaceSkillCatalogOperations,
        skills_root: Path,
    ) -> list[dict[str, Any]]:
        """Read exact local declarations from one immutable Trial Workspace."""

        root = Path(skills_root).expanduser().resolve()
        declarations: list[dict[str, Any]] = []
        if root.is_dir():
            for skill_dir in sorted(root.iterdir(), key=lambda item: item.name):
                if not skill_dir.is_dir() or skill_dir.name.startswith("."):
                    continue
                declaration = self.load_webui(
                    runtime,
                    operations,
                    skill_dir.name,
                    "trial",
                    root_override=root,
                    source_authority_override="immutable_trial_workspace",
                    include_component_updates=False,
                )
                if declaration:
                    declarations.append(declaration)

        if not any(item.get("skill") == "web_desktop_skill" for item in declarations):
            desktop = self.load_webui(
                runtime,
                operations,
                "web_desktop_skill",
                "default",
                include_component_updates=False,
            )
            if desktop:
                declarations.append(desktop)
        declarations = self._with_current_component_updates(operations, declarations)
        fingerprint = operations.fingerprint_json_like(declarations)
        runtime._last_skill_decls_fingerprint = fingerprint
        return declarations


    def collect_skill_decls(
        self,
        runtime: Any,
        operations: WebspaceSkillCatalogOperations,
        mode: str = "mixed",
        *,
        include_remote: bool = True,
        include_component_updates: bool = True,
    ) -> list[dict[str, Any]]:
        timings: dict[str, float] = {}
        runtime._last_skill_catalog_timings_ms = timings
        generation = operations.cache_state.skill_declarations_generation()
        stage_started = time.perf_counter()
        try:
            skills = operations.get_local_skill_capacity()
        except Exception:
            skills = []
        if not isinstance(skills, list):
            skills = []
        timings["capacity"] = round((time.perf_counter() - stage_started) * 1000, 3)

        stage_started = time.perf_counter()
        active_records = [
            rec
            for rec in skills
            if isinstance(rec, dict) and rec.get("active", True) and (rec.get("name") or rec.get("id"))
        ]
        # Observe the runtime owner's existing marker selection once per
        # addressed skill, on one normalized root. The same observation
        # drives both the source fingerprint and a cold declaration load.
        # This is a request-local observation, not a new active-slot owner.
        paths = runtime.ctx.paths
        try:
            skills_root = Path(paths.skills_dir()).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            skills_root = None
        runtime_sources: dict[str, dict[str, Any] | None] = {}

        def observe_source(skill_name: str) -> dict[str, Any] | None:
            if skill_name not in runtime_sources:
                runtime_sources[skill_name] = (
                    self._active_runtime_source(paths, skill_name, skills_root=skills_root)
                    if skills_root is not None else None
                )
            return runtime_sources[skill_name]

        def source_evidence(skill_name: str, *, dev: bool, source: dict[str, Any] | None) -> dict[str, Any]:
            return {
                "name": skill_name,
                "dev": dev,
                "runtime_version": str((source or {}).get("version") or ""),
                "runtime_slot": str((source or {}).get("slot") or ""),
                "resolved_manifest": str((source or {}).get("resolved_manifest") or ""),
                "skill_dir": str((source or {}).get("skill_dir") or ""),
                "manifest_path": str((source or {}).get("manifest_path") or ""),
                "source_stamp": (source or {}).get("source_stamp"),
            }

        selection_evidence: list[dict[str, Any]] = []
        for rec in active_records:
            skill_name = str(rec.get("name") or rec.get("id"))
            source = observe_source(skill_name) if mode != "dev" else None
            selection_evidence.append(source_evidence(skill_name, dev=bool(rec.get("dev")), source=source))
        # The built-in desktop contributes even when absent from capacity.
        # Its current slot must therefore be part of that same source cut.
        if "web_desktop_skill" not in runtime_sources:
            selection_evidence.append(source_evidence(
                "web_desktop_skill", dev=False, source=observe_source("web_desktop_skill"),
            ))
        selection_fingerprint = operations.fingerprint_json_like(selection_evidence)
        timings["active_source_identity"] = round((time.perf_counter() - stage_started) * 1000, 3)
        cache_key = f"local:{skills_root}:{mode}:{selection_fingerprint}"
        now = time.monotonic()
        ttl_s = operations.skill_decls_cache_ttl_s()
        cached = operations.cache_state.get_skill_declarations(cache_key, expected_generation=generation)
        # A catalog of addressed slots stays current while its observed files
        # match. Local editable fallbacks still get the configured refresh.
        active_slots_only = (
            mode != "dev"
            and all(entry["source_stamp"] and (mode == "workspace" or not entry["dev"])
                    for entry in selection_evidence)
        )
        if cached is not None and ttl_s > 0 and (active_slots_only or now - cached[0] <= ttl_s):
            decls, fingerprint = list(cached[2]), cached[1]
        else:
            stage_started = time.perf_counter()
            decls = self._collect_local_skill_decls(runtime, operations, mode, active_records,
                                                   runtime_sources, observe_source)
            timings["local_sources"] = round((time.perf_counter() - stage_started) * 1000, 3)
            stage_started = time.perf_counter()
            fingerprint = operations.fingerprint_json_like(decls)
            operations.cache_state.put_skill_declarations(
                cache_key,
                now,
                fingerprint,
                operations.clone_json_like(decls),
                dependency_refs=frozenset(f"skill:{entry['name']}" for entry in selection_evidence),
                expected_generation=generation,
            )
            timings["source_snapshot"] = round((time.perf_counter() - stage_started) * 1000, 3)

        if include_remote and mode != "dev":
            stage_started = time.perf_counter()
            member_key = f"{MEMBER_SKILL_DECLARATIONS_PREFIX}{skills_root}"
            members = operations.cache_state.get_skill_declarations(
                member_key, expected_generation=generation,
            )
            if members is not None and ttl_s > 0 and now - members[0] <= ttl_s:
                member_decls = members[2]
            else:
                member_decls = runtime._collect_remote_skill_decls()
                # Legacy member declarations can fall back to any local
                # skill, so local skill invalidations also drop this cache.
                operations.cache_state.put_skill_declarations(
                    member_key, now, "", operations.clone_json_like(member_decls),
                    expected_generation=generation,
                )
            if member_decls:
                decls.extend(member_decls)
                fingerprint = ""
            timings["member_sources"] = round((time.perf_counter() - stage_started) * 1000, 3)

        stage_started = time.perf_counter()
        result = self._with_current_component_updates(operations, decls) if include_component_updates else decls
        timings["current_notices"] = round((time.perf_counter() - stage_started) * 1000, 3)
        stage_started = time.perf_counter()
        runtime._last_skill_decls_fingerprint = (
            fingerprint if fingerprint and result is decls else operations.fingerprint_json_like(result)
        )
        timings["observed_fingerprint"] = round((time.perf_counter() - stage_started) * 1000, 3)
        return result

    def _collect_local_skill_decls(
        self,
        runtime: Any,
        operations: WebspaceSkillCatalogOperations,
        mode: str,
        active_records: list[dict[str, Any]],
        runtime_sources: Mapping[str, dict[str, Any] | None],
        observe_source: Any,
    ) -> list[dict[str, Any]]:
        decls: List[Dict[str, Any]] = []

        def load(skill_name: str, space: str) -> dict[str, Any] | None:
            if space != "dev":
                observe_source(skill_name)
            return self.load_webui(runtime, operations, skill_name, space,
                                   include_component_updates=False, runtime_sources=runtime_sources)

        for rec in active_records:
            name = rec.get("name") or rec.get("id")
            skill_name = str(name)

            if mode == "workspace":
                # Workspace mode: always use default webui.json regardless of
                # dev flag so that skills remain visible even when a dev
                # variant exists.
                decl = load(skill_name, "default")
                if decl:
                    decls.append(decl)
                continue

            if mode == "dev":
                # Dev mode: include all active skills but prefer dev webui.json
                # when present, falling back to workspace webui.json.
                decl = load(skill_name, "dev")
                if not decl:
                    decl = load(skill_name, "default")
                if decl:
                    decls.append(decl)
                continue

            # Mixed mode: include both dev and default variants as-is.
            space = "dev" if rec.get("dev") else "default"
            decl = load(skill_name, space)
            if decl:
                decls.append(decl)

        # Always ensure desktop skill's own webui.json is loaded so that
        # base desktop modals remain available even if not listed in capacity.
        try:
            desktop_decl = load("web_desktop_skill", "default")
        except Exception:
            desktop_decl = {}
        if isinstance(desktop_decl, dict) and desktop_decl:
            decls.append(desktop_decl)
        return decls


    def collect_remote_skill_decls(
        self,
        runtime: Any,
        operations: WebspaceSkillCatalogOperations,
    ) -> list[dict[str, Any]]:
        try:
            conf = operations.load_config()
        except Exception:
            conf = None
        if str(getattr(conf, "role", "") or "").strip().lower() != "hub":
            return []
        try:
            from adaos.services.registry.subnet_directory import get_directory

            nodes = get_directory().list_known_nodes()
        except Exception:
            nodes = []
        local_node_id = operations.local_node_id()
        detached_node_ids = operations.detached_member_node_ids()
        inventory_display = operations.member_device_inventory_display_map()
        decls: List[Dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            node_id = str(node.get("node_id") or "").strip()
            if not node_id or node_id == local_node_id:
                continue
            if node_id in detached_node_ids:
                continue
            runtime_projection = (
                node.get("runtime_projection")
                if isinstance(node.get("runtime_projection"), Mapping)
                else {}
            )
            snapshot = (
                runtime_projection.get("snapshot")
                if isinstance(runtime_projection.get("snapshot"), Mapping)
                else {}
            )
            snapshot_node_id = str(snapshot.get("node_id") or "").strip() if isinstance(snapshot, Mapping) else ""
            if snapshot_node_id and snapshot_node_id != node_id:
                continue
            catalog = (
                snapshot.get("desktop_catalog")
                if isinstance(snapshot.get("desktop_catalog"), Mapping)
                else {}
            )
            apps = catalog.get("apps") if isinstance(catalog.get("apps"), list) else []
            widgets = catalog.get("widgets") if isinstance(catalog.get("widgets"), list) else []
            registry = catalog.get("registry") if isinstance(catalog.get("registry"), Mapping) else {}
            resources = catalog.get("resources") if isinstance(catalog.get("resources"), Mapping) else {}
            raw_catalog_interface = catalog.get("interface") if isinstance(catalog.get("interface"), Mapping) else {}
            ui_interface = raw_catalog_interface if operations.looks_like_skill_ui_interface(raw_catalog_interface) else {}
            ui_interfaces = catalog.get("interfaces") if isinstance(catalog.get("interfaces"), Mapping) else {}
            if not ui_interfaces and raw_catalog_interface and not ui_interface:
                ui_interfaces = raw_catalog_interface
            webio = catalog.get("webio") if isinstance(catalog.get("webio"), Mapping) else {}
            ydoc_defaults = catalog.get("ydoc_defaults") if isinstance(catalog.get("ydoc_defaults"), Mapping) else {}
            if not apps and not widgets and not registry and not resources and not ui_interface and not ui_interfaces and not webio and not ydoc_defaults:
                capacity = node.get("capacity") if isinstance(node.get("capacity"), Mapping) else {}
                skills = capacity.get("skills") if isinstance(capacity.get("skills"), list) else []
                fallback_apps: list[dict[str, Any]] = []
                fallback_widgets: list[dict[str, Any]] = []
                fallback_registry: Dict[str, Any] = {"modals": {}, "widgets": {}}
                fallback_resources: Dict[str, Any] = {}
                fallback_interface: Dict[str, Any] = {}
                fallback_interfaces: Dict[str, Any] = {}
                fallback_webio: Dict[str, Any] = {"receivers": {}}
                fallback_ydoc_defaults: Dict[str, Any] = {}
                seen_skills: set[str] = set()
                for rec in skills:
                    if not isinstance(rec, Mapping):
                        continue
                    skill_name = str(rec.get("name") or rec.get("skill") or "").strip()
                    if not skill_name or skill_name in seen_skills:
                        continue
                    seen_skills.add(skill_name)
                    try:
                        # The member fallback copies static interface fields,
                        # never the local node's release notice or readiness.
                        local_decl = runtime._load_webui(skill_name, "default", include_component_updates=False)
                    except Exception:
                        local_decl = None
                    if not isinstance(local_decl, Mapping) or not local_decl:
                        continue
                    local_apps = local_decl.get("apps") if isinstance(local_decl.get("apps"), list) else []
                    local_widgets = local_decl.get("widgets") if isinstance(local_decl.get("widgets"), list) else []
                    fallback_apps.extend([dict(item) for item in local_apps if isinstance(item, dict)])
                    fallback_widgets.extend([dict(item) for item in local_widgets if isinstance(item, dict)])
                    local_registry = local_decl.get("registry") if isinstance(local_decl.get("registry"), Mapping) else {}
                    for group in ("modals", "widgets"):
                        src = local_registry.get(group) if isinstance(local_registry.get(group), Mapping) else {}
                        dst = fallback_registry.setdefault(group, {})
                        if isinstance(dst, dict):
                            for key, value in src.items():
                                dst.setdefault(str(key), value)
                    local_resources = local_decl.get("resources") if isinstance(local_decl.get("resources"), Mapping) else {}
                    for key, value in local_resources.items():
                        fallback_resources.setdefault(str(key), value)
                    local_interface = local_decl.get("interface") if isinstance(local_decl.get("interface"), Mapping) else {}
                    if local_interface and not fallback_interface:
                        fallback_interface = operations.clone_json_like(local_interface)
                    if local_interface and skill_name:
                        fallback_interfaces.setdefault(skill_name, operations.clone_json_like(local_interface))
                    local_webio = local_decl.get("webio") if isinstance(local_decl.get("webio"), Mapping) else {}
                    local_receivers = local_webio.get("receivers") if isinstance(local_webio.get("receivers"), Mapping) else {}
                    receivers_dst = fallback_webio.setdefault("receivers", {})
                    if isinstance(receivers_dst, dict):
                        for key, value in local_receivers.items():
                            receivers_dst.setdefault(str(key), value)
                    local_defaults = local_decl.get("ydoc_defaults") if isinstance(local_decl.get("ydoc_defaults"), Mapping) else {}
                    for key, value in local_defaults.items():
                        fallback_ydoc_defaults.setdefault(str(key), value)
                apps = fallback_apps
                widgets = fallback_widgets
                registry = fallback_registry
                resources = fallback_resources
                ui_interface = fallback_interface
                ui_interfaces = fallback_interfaces
                webio = fallback_webio
                ydoc_defaults = fallback_ydoc_defaults
            if not apps and not widgets and not registry and not resources and not ui_interface and not ui_interfaces and not webio and not ydoc_defaults:
                continue
            display = operations.remote_member_node_display(node, inventory_display=inventory_display)
            modal_id_map = operations.node_scoped_modal_ids(registry, node_id=node_id)
            decl: Dict[str, Any] = {
                "skill": f"subnet.member.{node_id}",
                "space": "default",
                "node_id": node_id,
                "apps": [],
                "widgets": [],
                "resources": {},
                "interface": operations.coerce_dict(ui_interface),
                "interfaces": {},
                "registry": {"modals": {}, "widgets": {}},
                "webio": {"receivers": {}},
                "ydoc_defaults": {},
                "contributions": [],
            }
            mod_spec = registry.get("modals") if isinstance(registry.get("modals"), Mapping) else {}
            if isinstance(mod_spec, Mapping):
                for key, value in mod_spec.items():
                    token = str(key or "").strip()
                    if not token:
                        continue
                    scoped_token = modal_id_map.get(token, operations.node_scoped_catalog_id(node_id, token))
                    decl["registry"]["modals"][scoped_token] = operations.mark_modal_def(
                        operations.apply_node_context_to_ui(
                            value,
                            display,
                            node_id=node_id,
                            modal_id_map=modal_id_map,
                            override_node_display=True,
                        ),
                        source=f"skill:subnet.member.{node_id}",
                        skill=f"subnet.member.{node_id}",
                        dev=False,
                    )
            wid_spec = registry.get("widgets") if isinstance(registry.get("widgets"), Mapping) else {}
            if isinstance(wid_spec, Mapping):
                for key, value in wid_spec.items():
                    token = str(key or "").strip()
                    if not token:
                        continue
                    scoped_token = operations.node_scoped_catalog_id(node_id, token)
                    decl["registry"]["widgets"][scoped_token] = operations.apply_node_context_to_ui(
                        value,
                        display,
                        node_id=node_id,
                        modal_id_map=modal_id_map,
                        override_node_display=True,
                    )
            if isinstance(resources, Mapping):
                for key, value in resources.items():
                    token = str(key or "").strip()
                    if token:
                        decl["resources"][token] = operations.clone_json_like(value)
            if isinstance(ui_interfaces, Mapping):
                for key, value in ui_interfaces.items():
                    token = str(key or "").strip()
                    if token and isinstance(value, Mapping):
                        decl["interfaces"][token] = operations.clone_json_like(value)
            webio_receivers = webio.get("receivers") if isinstance(webio.get("receivers"), Mapping) else {}
            if isinstance(webio_receivers, Mapping):
                for key, value in webio_receivers.items():
                    token = str(key or "").strip()
                    if token:
                        decl["webio"]["receivers"][token] = operations.normalize_webio_receiver(value)
            for path, value in ydoc_defaults.items():
                token = str(path or "").strip()
                if token:
                    scoped_node_id = operations.node_scoped_data_path_node_id(token)
                    if scoped_node_id and scoped_node_id != node_id:
                        continue
                    decl["ydoc_defaults"][operations.node_scope_data_path(token, node_id)] = operations.clone_json_like(value)
            for item in apps:
                if not isinstance(item, dict):
                    continue
                if operations.catalog_entry_is_foreign_relay(item, node_id=node_id):
                    continue
                scenario_id = str(item.get("scenario_id") or "").strip()
                if scenario_id and not operations.scenario_exists_for_switch(scenario_id, space="workspace"):
                    continue
                entry = operations.scope_remote_catalog_entry_id(
                    operations.apply_node_context_to_ui(
                        item,
                        display,
                        node_id=node_id,
                        modal_id_map=modal_id_map,
                        override_node_display=True,
                    ),
                    node_id=node_id,
                )
                decl["apps"].append(entry)
                app_id = str(entry.get("id") or "").strip()
                if app_id:
                    decl["contributions"].append(
                        {
                            "extensionPoint": "desktop.apps",
                            "type": "app",
                            "id": app_id,
                            "autoInstall": True,
                        }
                    )
            for item in widgets:
                if not isinstance(item, dict):
                    continue
                if operations.catalog_entry_is_foreign_relay(item, node_id=node_id):
                    continue
                entry = operations.scope_remote_catalog_entry_id(
                    operations.apply_node_context_to_ui(
                        item,
                        display,
                        node_id=node_id,
                        modal_id_map=modal_id_map,
                        override_node_display=True,
                    ),
                    node_id=node_id,
                )
                decl["widgets"].append(entry)
                widget_id = str(entry.get("id") or "").strip()
                if widget_id:
                    decl["contributions"].append(
                        {
                            "extensionPoint": "desktop.widgets",
                            "type": "widget",
                            "id": widget_id,
                            "autoInstall": True,
                        }
                    )
            if (
                decl["apps"]
                or decl["widgets"]
                or decl["resources"]
                or decl["interface"]
                or decl["interfaces"]
                or decl["registry"]["modals"]
                or decl["registry"]["widgets"]
                or decl["webio"]["receivers"]
                or decl["ydoc_defaults"]
            ):
                decls.append(decl)
        return decls

