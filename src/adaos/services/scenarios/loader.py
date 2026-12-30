from __future__ import annotations

import copy
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import logging
from pathlib import Path
import stat as stat_module
from typing import Any, Callable, Dict, Iterable, Iterator, Tuple
from zipfile import ZipFile

import yaml

from adaos.services.agent_context import get_ctx
from adaos.services.workspace_registry import resolve_workspace_registry_install_name

_log = logging.getLogger("adaos.scenarios.loader")
FileStamp = Tuple[str, int, int, int, int, int]
_CONTENT_CACHE: Dict[Tuple[str, str], Tuple[FileStamp, Dict[str, Any]]] = {}
_MANIFEST_CACHE: Dict[Tuple[str, str], Tuple[FileStamp, Dict[str, Any]]] = {}
_SOURCE_FINGERPRINT_CACHE: Dict[
    Tuple[str, str],
    Tuple[Tuple[FileStamp, ...], str],
] = {}


def _observed_file_stamp(path: Path, observed, *, resolved: bool = False) -> FileStamp:
    # stat follows the actual source. Preserve its file identity as well as
    # times and size so a replacement or symlink retarget cannot reuse the
    # old mapping. A known inode does not require another realpath on every
    # warm source observation; filesystems without it retain that fallback.
    inode = int(getattr(observed, "st_ino", 0) or 0)
    device = int(getattr(observed, "st_dev", 0) or 0)
    address = path if resolved else path.absolute() if inode else path.resolve()
    return (str(address), device, inode, int(observed.st_mtime_ns),
            int(observed.st_ctime_ns), int(observed.st_size))


def _file_stamp(path: Path) -> FileStamp:
    return _observed_file_stamp(path, path.stat())


def _safe_file_stamp(path: Path, *, resolved: bool = False) -> FileStamp | None:
    try:
        observed = path.stat()
        if not stat_module.S_ISREG(observed.st_mode):
            return None
        return _observed_file_stamp(path, observed, resolved=resolved)
    except Exception:
        return None


def _safe_file_content_fingerprint(path: Path) -> Tuple[str, int] | None:
    """Return a location-independent fingerprint for a scenario source file.

    Scenario packages are extracted into alternating runtime slots.  Absolute
    paths and extraction mtimes therefore are not part of the semantic source
    identity: using them makes an unchanged release miss the materialization
    cache after every core update.  The byte digest still invalidates the
    cache for every source change, including same-size rewrites.
    """

    try:
        if not path.is_file():
            return None
        content = path.read_bytes()
        return (hashlib.sha256(content).hexdigest(), len(content))
    except Exception:
        return None


def _read_cached_mapping_file(
    *,
    cache: Dict[Tuple[str, str], Tuple[FileStamp, Dict[str, Any]]],
    key: Tuple[str, str],
    path: Path,
    reader: Callable[[str], Any],
    encoding: str,
    stamp: FileStamp | None = None,
) -> Dict[str, Any]:
    if stamp is None:
        stamp = _file_stamp(path)
    cached = cache.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]

    try:
        raw = path.read_text(encoding=encoding)
        data = reader(raw) or {}
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}
    cache[key] = (stamp, data)
    return data


def _scenario_root_for_space(scenario_id: str, space: str) -> Path:
    """
    Internal helper that resolves scenario root for the given space
    ("workspace" or "dev").
    """
    ctx = get_ctx()
    if space == "dev":
        base = ctx.paths.dev_scenarios_dir()
    else:
        base = ctx.paths.scenarios_dir()
    base = Path(base).expanduser().resolve()
    workspace_root = base.parent
    try:
        install_name, entry = resolve_workspace_registry_install_name(
            workspace_root,
            kind="scenarios",
            name_or_id=scenario_id,
            fallback_to_scan=False,
        )
    except Exception:
        install_name, entry = scenario_id, None
        _log.debug(
            "failed to resolve scenario root through registry id=%s space=%s",
            scenario_id,
            space,
            exc_info=True,
        )
    resolved = base / str(install_name or scenario_id).strip()
    if entry is not None or resolved.exists():
        return resolved
    return base / scenario_id


def _repo_workspace_scenario_root(scenario_id: str) -> Path | None:
    try:
        ctx = get_ctx()
        repo_root_attr = getattr(ctx.paths, "repo_root", None)
        repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
        if not repo_root:
            return None
        return (
            Path(repo_root).expanduser().resolve()
            / ".adaos"
            / "workspace"
            / "scenarios"
            / scenario_id
        )
    except Exception:
        return None


def _candidate_roots(scenario_id: str, space: str) -> Iterator[Path]:
    primary = _scenario_root_for_space(scenario_id, space)
    yield primary
    fallback = _repo_workspace_scenario_root(scenario_id)
    if fallback is not None and fallback != primary:
        yield fallback


def scenario_root(scenario_id: str) -> Path:
    """
    Resolve the filesystem root for a scenario in the main workspace,
    e.g. ``<base_dir>/.adaos/workspace/scenarios/<scenario_id>/``.

    For dev scenarios use :func:`scenario_root_for_space` instead.
    """
    return _scenario_root_for_space(scenario_id, "workspace")


def scenario_root_for_space(scenario_id: str, space: str) -> Path:
    """
    Resolve the filesystem root for a scenario in the requested space:

      - "workspace" (default) — regular installed scenarios,
      - "dev"                — dev workspace scenarios.
    """
    if space not in ("workspace", "dev"):
        space = "workspace"
    return _scenario_root_for_space(scenario_id, space)


def read_manifest(
    scenario_id: str, *, space: str = "workspace",
    observe_candidate: Callable[[Path], None] | None = None,
) -> Dict[str, Any]:
    """
    Read scenario.yaml for a given scenario id. Returns {} if missing.

    When ``space="dev"`` the loader looks under ``dev_scenarios_dir``.
    An observation records the exact addressed inputs before reading, including
    missing candidates that could subsequently take precedence.
    """
    key = (str(scenario_id), str(space))
    candidates: Iterable[Path] = (root / "scenario.yaml" for root in _candidate_roots(scenario_id, space))
    if observe_candidate is not None:
        candidates = tuple(candidates)
        for path in candidates:
            observe_candidate(path)
    for path in candidates:
        if not path.exists():
            continue
        data = _read_cached_mapping_file(
            cache=_MANIFEST_CACHE,
            key=key,
            path=path,
            reader=yaml.safe_load,
            encoding="utf-8",
        )
        if data:
            return data
        return {}
    _MANIFEST_CACHE.pop(key, None)
    return {}


def _installed_management_scenario(scenario_id: str, space: str) -> tuple[Path, str] | None:
    if scenario_id != "web_desktop" or space != "workspace":
        return None

    from adaos.services.applications.store import ApplicationStore

    state_dir = Path(get_ctx().paths.state_dir())
    store = ApplicationStore(state_dir)
    try:
        installation = store.get_installation(scenario_id)
    except FileNotFoundError:
        return None
    if installation.status != "active":
        return None
    release = store.get_release(scenario_id, installation.installed_release_digest)
    component = next(
        (item for item in release.project_release.components if item.key == "scenario:web_desktop"), None,
    )
    if component is None:
        raise ValueError("installed Management release is missing its scenario package")
    return state_dir / "artifact_pipeline" / "packages", component.digest


@lru_cache(maxsize=8)
def _read_installed_scenario_content(package_root: Path, digest: str) -> Dict[str, Any]:
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore

    archive, _ = ContentAddressedPackageStore(package_root).read_verified(digest)
    with ZipFile(BytesIO(archive)) as package:
        manifest = yaml.safe_load(package.read("scenario.yaml")) or {}
        reference = (manifest.get("ui") or {}).get("manifest")
        if not reference and "scenario.json" in package.namelist():
            manifest = json.loads(package.read("scenario.json"))
            reference = (manifest.get("ui") or {}).get("manifest")
        if not reference:
            return manifest
        if Path(reference).name != reference:
            raise ValueError("unsafe installed scenario UI descriptor")
        webui = json.loads(package.read(reference))
        if not isinstance(webui, dict) or not isinstance(webui.get("ui"), dict):
            raise ValueError("installed scenario descriptor must contain a UI object")
        return _merge_ui_manifest(manifest, webui)


def read_content(scenario_id: str, *, space: str = "workspace") -> Dict[str, Any]:
    """
    Resolve runtime content from the canonical scenario manifest.

    ``scenario.yaml`` is authoritative. When it references ``ui.manifest``,
    the adjacent descriptor is resolved from that reference. ``scenario.json``
    remains a compatibility fallback only for older packages whose YAML does
    not declare a UI descriptor.

    When ``space="dev"`` the loader looks under ``dev_scenarios_dir``.
    """
    installed = _installed_management_scenario(scenario_id, space)
    if installed is not None:
        # Installed Management uses its admitted skill interface. Separate
        # workspace edits must not inject calls into that release's page.
        return copy.deepcopy(_read_installed_scenario_content(*installed))

    key = (str(scenario_id), str(space))
    for root in _candidate_roots(scenario_id, space):
        manifest_path = root / "scenario.yaml"
        manifest: Dict[str, Any] = {}
        if manifest_path.is_file():
            manifest = _read_cached_mapping_file(
                cache=_CONTENT_CACHE,
                key=key,
                path=manifest_path,
                reader=yaml.safe_load,
                encoding="utf-8",
            )
            manifest_ui = (
                manifest.get("ui") if isinstance(manifest.get("ui"), dict) else {}
            )
            if str(manifest_ui.get("manifest") or "").strip():
                _log.debug(
                    "reading scenario '%s' UI from YAML manifest %s",
                    scenario_id,
                    manifest_path,
                )
                return _resolve_ui_manifest(manifest, scenario_root=root)

        # Compatibility only: older scenarios stored their complete runtime
        # descriptor in scenario.json. New packages use scenario.yaml as the
        # source of truth and reference the adjacent webui.json from there.
        content_path = root / "scenario.json"
        if content_path.is_file():
            _log.debug(
                "reading legacy scenario '%s' content from %s",
                scenario_id,
                content_path,
            )
            content = _read_cached_mapping_file(
                cache=_CONTENT_CACHE,
                key=key,
                path=content_path,
                reader=json.loads,
                encoding="utf-8-sig",
            )
            return _resolve_ui_manifest(content, scenario_root=root)
        if manifest:
            return _resolve_ui_manifest(manifest, scenario_root=root)
    _log.debug(
        "scenario '%s' has no canonical manifest in any candidate roots", scenario_id
    )
    _CONTENT_CACHE.pop(key, None)
    return {}


def scenario_source_fingerprint(scenario_id: str, *, space: str = "workspace") -> str:
    """
    Return a content-addressed fingerprint for the scenario source.

    Runtime materialization cache keys need to change when the source scenario
    changes, but package relocation or extraction into another runtime slot
    must not invalidate an otherwise reusable materialization. Track the
    content of files that can feed read_content/read_manifest, including
    Builder UI manifests referenced from scenario.json.
    """
    token = str(scenario_id or "").strip()
    if not token:
        return ""
    normalized_space = "dev" if str(space or "").strip() == "dev" else "workspace"
    installed = _installed_management_scenario(token, normalized_space)
    if installed is not None:
        return installed[1].removeprefix("sha256:")

    files: list[tuple[str, str, int]] = []
    for root in _candidate_roots(token, normalized_space):
        root = Path(root)
        manifest_name = ""
        yaml_path = root / "scenario.yaml"
        content_path = root / "scenario.json"
        yaml_stamp = _safe_file_stamp(yaml_path)
        content_stamp = _safe_file_stamp(content_path)
        if yaml_stamp is not None:
            try:
                raw = _read_cached_mapping_file(
                    cache=_MANIFEST_CACHE,
                    key=(token, normalized_space),
                    path=yaml_path,
                    reader=yaml.safe_load,
                    encoding="utf-8",
                    stamp=yaml_stamp,
                )
            except Exception:
                raw = {}
            ui = (
                raw.get("ui")
                if isinstance(raw, dict) and isinstance(raw.get("ui"), dict)
                else {}
            )
            manifest_name = (
                str(ui.get("manifest") or "").strip() if isinstance(ui, dict) else ""
            )
        if not manifest_name and content_stamp is not None:
            try:
                raw = _read_cached_mapping_file(
                    cache=_CONTENT_CACHE,
                    key=(token, normalized_space),
                    path=content_path,
                    reader=json.loads,
                    encoding="utf-8-sig",
                    stamp=content_stamp,
                )
            except Exception:
                raw = {}
            ui = (
                raw.get("ui")
                if isinstance(raw, dict) and isinstance(raw.get("ui"), dict)
                else {}
            )
            manifest_name = (
                str(ui.get("manifest") or "").strip() if isinstance(ui, dict) else ""
            )
        source_paths = [root / "scenario.yaml", root / "scenario.json"]
        source_stamps = [yaml_stamp, content_stamp]
        if manifest_name:
            try:
                manifest_path = (root / manifest_name).resolve()
                root_resolved = root.resolve()
                if manifest_path.parent == root_resolved:
                    source_paths.append(manifest_path)
                    source_stamps.append(_safe_file_stamp(manifest_path, resolved=True))
            except Exception:
                pass

        # Fingerprinting used to parse and hash the complete webui.json on
        # every materialization identity lookup.  A first page opens several
        # such lookups concurrently, so a cold or busy Windows volume turned
        # a 230 KiB source into seconds of repeated I/O.  File stamps are the
        # invalidation key; bytes are hashed only after an actual source
        # change.  The digest itself remains location-independent.
        # One actual witness for each file drives both the parsed manifest
        # and its content identity. Do not stat/resolve the same source again
        # after reading its cached mapping.
        stamps = tuple(stamp for stamp in source_stamps if stamp is not None)
        if not stamps:
            continue
        cache_key = (token, normalized_space)
        cached = _SOURCE_FINGERPRINT_CACHE.get(cache_key)
        if cached is not None and cached[0] == stamps:
            return cached[1]
        for path in source_paths:
            fingerprint = _safe_file_content_fingerprint(Path(path))
            if fingerprint is not None:
                files.append((Path(path).name, fingerprint[0], fingerprint[1]))
        if files:
            break
    if not files:
        return ""
    snapshot = {
        "scenario_id": token,
        "space": normalized_space,
        "files": files,
    }
    encoded = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    fingerprint = hashlib.sha1(encoded).hexdigest()[:16]
    _SOURCE_FINGERPRINT_CACHE[(token, normalized_space)] = (stamps, fingerprint)
    return fingerprint


def _resolve_ui_manifest(
    content: Dict[str, Any], *, scenario_root: Path
) -> Dict[str, Any]:
    """Resolve a Builder-owned scenario ``webui.json`` into runtime content.

    Builder keeps the complete editable UI descriptor next to ``scenario.json``.
    A realized scenario may reference it with ``ui.manifest``; the runtime still
    consumes the ordinary scenario ``ui`` and ``data`` branches, so resolve the
    reference here instead of silently materializing an empty desktop.
    """
    ui = content.get("ui") if isinstance(content.get("ui"), dict) else {}
    manifest_name = str(ui.get("manifest") or "").strip()
    if not manifest_name:
        return content

    manifest_path = (scenario_root / manifest_name).resolve()
    root = scenario_root.resolve()
    if manifest_path.parent != root or not manifest_path.is_file():
        _log.warning("scenario UI manifest is missing or unsafe: %s", manifest_path)
        return content
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except Exception:
        _log.warning(
            "failed to read scenario UI manifest %s", manifest_path, exc_info=True
        )
        return content
    if not isinstance(manifest, dict) or not isinstance(manifest.get("ui"), dict):
        _log.warning(
            "scenario UI manifest must contain an object ui branch: %s", manifest_path
        )
        return content
    return _merge_ui_manifest(content, manifest)


def _merge_ui_manifest(content: Dict[str, Any], manifest: Dict[str, Any]) -> Dict[str, Any]:
    resolved = copy.deepcopy(content)
    resolved["ui"] = copy.deepcopy(manifest["ui"])
    for key in ("registry", "catalog", "webio"):
        if key not in resolved and isinstance(manifest.get(key), dict):
            resolved[key] = copy.deepcopy(manifest[key])

    defaults = manifest.get("ydoc_defaults")
    if isinstance(defaults, dict):
        # Cold bootstrap consumes the materialized data below. Preserve the
        # explicit declaration as well: ordinary pointer materialization must
        # not copy the entire scenario data branch or re-seed the live room.
        resolved["ydoc_defaults"] = copy.deepcopy(defaults)
        data = resolved.setdefault("data", {})
        if isinstance(data, dict):
            for raw_path, value in defaults.items():
                parts = [part for part in str(raw_path).strip("/").split("/") if part]
                if (
                    not parts
                    or parts[0] != "data"
                    or any(part in {".", ".."} for part in parts)
                ):
                    continue
                cursor = data
                for part in parts[1:-1]:
                    child = cursor.get(part)
                    if not isinstance(child, dict):
                        child = {}
                        cursor[part] = child
                    cursor = child
                if len(parts) > 1 and parts[-1] not in cursor:
                    cursor[parts[-1]] = copy.deepcopy(value)
    return resolved


def scenario_workspace_ydoc_defaults(content: Dict[str, Any]) -> Dict[str, Any]:
    """Defaults for explicitly workspace-addressed scenario Y sources.

    This is a narrow profile of the existing shipped default declaration. Only
    literal values on the same canonical custom data path as an authored
    workspace/shared/local binding qualify. Do not infer a provider address,
    import live ``data``, or seed runtime-owned branches during navigation.
    """
    from adaos.services.scenario.node_data_scope import workspace_default_data_path

    defaults = content.get("ydoc_defaults")
    if not isinstance(defaults, dict) or not defaults:
        return {}
    bindings: set[tuple[str, ...]] = set()
    pending = [content.get("ui")]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            source = node.get("dataSource")
            if (
                isinstance(source, dict)
                and source.get("kind") == "y"
                and source.get("scope") in ("workspace", "shared", "local")
                and not (source.get("nodeId") or source.get("node_id"))
            ):
                path = workspace_default_data_path(source.get("path"))
                if path is not None:
                    bindings.add(path)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)

    selected: Dict[str, Any] = {}
    for raw_path, value in defaults.items():
        path = workspace_default_data_path(raw_path)
        if path is None:
            continue
        if any(path[:len(binding)] == binding for binding in bindings):
            selected.setdefault("/".join(path), value)
            continue
        # An ancestor default may contain a view's bound child. Extract only
        # that declared literal, not its unbound siblings.
        for binding in sorted(bindings):
            if binding[:len(path)] != path:
                continue
            child = value
            for part in binding[len(path):]:
                if not isinstance(child, dict) or part not in child:
                    break
                child = child[part]
            else:
                selected.setdefault("/".join(binding), child)
    return selected


def scenario_exists(scenario_id: str, *, space: str = "workspace") -> bool:
    """
    Cheap existence probe used by pointer-first scenario switching.

    This avoids loading/parsing full scenario content when the caller only
    needs to confirm that a scenario is present in the requested source space.
    """
    for root in _candidate_roots(scenario_id, space):
        if (root / "scenario.yaml").exists():
            return True
    return False


def invalidate_cache(
    *, scenario_id: str | None = None, space: str | None = None
) -> None:
    """
    Invalidate cached canonical manifests and resolved runtime content. This is
    required for workflows like desktop.webspace.reload which expect updated
    UI/NLU definitions to be picked up without restarting the hub process.
    """
    keys = list(_CONTENT_CACHE.keys())
    for key in keys:
        sid, sp = key
        if scenario_id is not None and sid != str(scenario_id):
            continue
        if space is not None and sp != str(space):
            continue
        _CONTENT_CACHE.pop(key, None)
    keys = list(_MANIFEST_CACHE.keys())
    for key in keys:
        sid, sp = key
        if scenario_id is not None and sid != str(scenario_id):
            continue
        if space is not None and sp != str(space):
            continue
        _MANIFEST_CACHE.pop(key, None)
    keys = list(_SOURCE_FINGERPRINT_CACHE.keys())
    for key in keys:
        sid, sp = key
        if scenario_id is not None and sid != str(scenario_id):
            continue
        if space is not None and sp != str(space):
            continue
        _SOURCE_FINGERPRINT_CACHE.pop(key, None)


__all__ = [
    "scenario_root",
    "scenario_root_for_space",
    "read_manifest",
    "read_content",
    "scenario_exists",
    "scenario_source_fingerprint",
    "invalidate_cache",
]
