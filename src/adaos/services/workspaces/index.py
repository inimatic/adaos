from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional, Iterable, List, Any, Callable, TYPE_CHECKING
import copy
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from uuid import uuid4

from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit
from adaos.services.yjs.store import ystore_path_for_webspace
from adaos.services.yjs.webspace import coerce_webspace_id, default_webspace_id, dev_webspace_id

if TYPE_CHECKING:
    from adaos.services.workspaces.selection_recovery import DeferredWorkspaceSelection
    from adaos.services.yjs.projection_convergence import NavigationSelectorReceipt

DEFAULT_HOME_SCENARIO = "web_desktop"
KIND_WORKSPACE = "workspace"
KIND_DEV = "dev"
SOURCE_MODE_WORKSPACE = "workspace"
SOURCE_MODE_DEV = "dev"

_ROW_SELECT = (
    "workspace_id, path, created_at, display_name, "
    "kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json, selection_revision"
)

_UNSET = object()

_log = logging.getLogger("adaos.workspaces.index")
_WORKSPACE_SCHEMA_REVISION = "2026-12-16.1"
_WORKSPACE_SCHEMA_LOCK = threading.RLock()
_ENSURED_WORKSPACE_SCHEMA_REVISIONS: set[tuple[str, str]] = set()
_WARNED_UNRESOLVED_WORKSPACE_IDS: set[str] = set()
@dataclass(frozen=True, slots=True)
class _PendingScenarioOverlay:
    scenario_id: Any
    requested_at: float
    reason: str
    navigation_id: str | None = None
    deferred_selection: DeferredWorkspaceSelection | None = None


_PENDING_CURRENT_SCENARIO_OVERLAYS: dict[str, _PendingScenarioOverlay] = {}
_INFLIGHT_CURRENT_SCENARIO_OVERLAYS: dict[str, _PendingScenarioOverlay] = {}
_CURRENT_SCENARIO_OVERLAY_WORKER: threading.Thread | None = None
_WORKSPACE_PERSISTENCE_DIAGNOSTICS: dict[str, Any] = {
    "schema_revision": _WORKSPACE_SCHEMA_REVISION,
    "schema_ensure_total": 0,
    "schema_cache_hit_total": 0,
    "schema_apply_total": 0,
    "schema_lock_error_total": 0,
    "last_schema_identity": "",
    "last_schema_wait_ms": 0.0,
    "max_schema_wait_ms": 0.0,
    "last_schema_apply_ms": 0.0,
    "max_schema_apply_ms": 0.0,
    "last_schema_error": "",
    "last_schema_error_at": None,
    "overlay_deferred_total": 0,
    "overlay_coalesced_total": 0,
    "overlay_retry_total": 0,
    "overlay_recovered_total": 0,
    "overlay_failed_total": 0,
    "overlay_superseded_total": 0,
    "overlay_fast_write_total": 0,
    "overlay_fast_lock_total": 0,
    "overlay_fast_timeout_ms": None,
    "last_overlay_fast_write_ms": 0.0,
    "max_overlay_fast_write_ms": 0.0,
    "last_overlay_deferred_at": None,
    "last_overlay_recovered_at": None,
    "last_overlay_error": "",
    "last_overlay_webspace_id": "",
    "last_overlay_scenario_id": "",
    "last_overlay_reason": "",
}


def _normalize_workspace_id(value: Any) -> str:
    return coerce_webspace_id(value, fallback=default_webspace_id())


def _is_concrete_workspace_id(value: Any) -> bool:
    """Return whether *value* is a materialized workspace identity.

    Runtime expressions are valid in declarative UI artifacts, but must be
    resolved before they reach the durable workspace catalog.  Older runtimes
    could persist values such as ``$runtime.webspace_id`` when that resolution
    was skipped; keep those legacy rows recoverable in storage while excluding
    them from runtime projections.
    """

    token = str(value or "").strip()
    if not token:
        return False
    return not (
        token.startswith("$")
        or "${" in token
        or "{{" in token
        or "}}" in token
    )


def _require_concrete_workspace_id(value: Any) -> str:
    workspace_id = _normalize_workspace_id(value)
    if not _is_concrete_workspace_id(workspace_id):
        raise ValueError("workspace_id must be resolved before persistence")
    return workspace_id


def _canonical_manifest(manifest: "WebspaceManifest") -> "WebspaceManifest":
    workspace_id = _normalize_workspace_id(manifest.workspace_id)
    if workspace_id == manifest.workspace_id:
        return manifest
    return replace(
        manifest,
        workspace_id=workspace_id,
        path=str(ystore_path_for_webspace(workspace_id)),
    )


def _dedupe_manifest_rows(rows: Iterable["WebspaceManifest"]) -> List["WebspaceManifest"]:
    manifests = list(rows)
    raw_ids = {str(row.workspace_id or "").strip() for row in manifests}
    seen: set[str] = set()
    out: List[WebspaceManifest] = []
    for row in manifests:
        raw_id = str(row.workspace_id or "").strip()
        if not _is_concrete_workspace_id(raw_id):
            with _WORKSPACE_SCHEMA_LOCK:
                first_observation = raw_id not in _WARNED_UNRESOLVED_WORKSPACE_IDS
                _WARNED_UNRESOLVED_WORKSPACE_IDS.add(raw_id)
            if first_observation:
                _log.warning(
                    "ignoring unresolved workspace catalog row workspace_id=%r",
                    raw_id,
                )
            continue
        normalized_id = _normalize_workspace_id(raw_id)
        if raw_id != normalized_id and normalized_id in raw_ids:
            continue
        manifest = _canonical_manifest(row)
        if manifest.workspace_id in seen:
            continue
        seen.add(manifest.workspace_id)
        out.append(manifest)
    return out


def _workspace_event_payload(
    row: "WebspaceManifest",
    *,
    catalog_version: int | None = None,
) -> dict[str, Any]:
    return {
        "workspace_id": row.workspace_id,
        "display_name": row.display_name,
        "kind": row.kind,
        "home_scenario": row.home_scenario,
        "source_mode": row.source_mode,
        "owner_scope": row.owner_scope,
        "profile_scope": row.profile_scope,
        "device_binding": row.device_binding,
        "catalog_version": (
            int(catalog_version)
            if catalog_version is not None
            else workspace_catalog_version()
        ),
    }


def _emit_workspace_event(
    event_type: str,
    row: "WebspaceManifest" | None = None,
    *,
    workspace_id: str | None = None,
    catalog_version: int | None = None,
) -> None:
    try:
        ctx = get_ctx()
        payload = (
            _workspace_event_payload(row, catalog_version=catalog_version)
            if row is not None
            else {
                "workspace_id": str(workspace_id or "").strip(),
                "catalog_version": workspace_catalog_version(),
            }
        )
        emit(ctx.bus, event_type, payload, "workspaces.index")
    except Exception:
        pass


def _is_dev_display_name(value: Optional[str]) -> bool:
    if not value:
        return False
    return str(value).lstrip().upper().startswith("DEV:")


def _normalize_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _dedupe_text_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        token = str(value or "").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def _normalize_overlay_widget_list(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        item_id = _normalize_optional_text(value.get("id"))
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        try:
            payload = copy.deepcopy(value)
        except Exception:
            payload = {str(k): v for k, v in value.items()}
        payload["id"] = item_id
        item_type = _normalize_optional_text(payload.get("type"))
        if item_type is not None:
            payload["type"] = item_type
        out.append(payload)
    return out


def _clone_overlay_json_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    try:
        payload = copy.deepcopy(value)
    except Exception:
        payload = {str(k): v for k, v in value.items()}
    return payload if isinstance(payload, dict) else {}


def _clone_overlay_json_list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        return []
    try:
        payload = copy.deepcopy(value)
    except Exception:
        payload = list(value)
    return payload if isinstance(payload, list) else []


def _clone_overlay_text_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        token = str(item or "").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def _normalize_home_scenario_ref(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    scenario_id = _normalize_optional_text(
        value.get("scenario_id") or value.get("id") or value.get("name")
    )
    if not scenario_id:
        return {}
    out: dict[str, Any] = {"scenario_id": scenario_id}
    application_id = _normalize_optional_text(value.get("application_id"))
    if application_id:
        out["application_id"] = application_id
    node_id = _normalize_optional_text(value.get("node_id") or value.get("nodeId"))
    if node_id:
        out["node_id"] = node_id
    node_label = _normalize_optional_text(
        value.get("node_label")
        or value.get("nodeLabel")
        or value.get("node_name")
        or value.get("nodeName")
    )
    if node_label:
        out["node_label"] = node_label
    title = _normalize_optional_text(value.get("title") or value.get("scenario_title"))
    if title and title != scenario_id:
        out["title"] = title
    return out


def _normalize_current_scenario(value: Any) -> Optional[str]:
    return _normalize_optional_text(value)


def _normalize_ui_overlay_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    desktop_raw = value.get("desktop") if isinstance(value.get("desktop"), dict) else {}
    legacy_installed_raw = value.get("installed") if isinstance(value.get("installed"), dict) else {}
    installed_source = (
        desktop_raw.get("installed")
        if isinstance(desktop_raw.get("installed"), dict)
        else legacy_installed_raw
    )
    legacy_pinned_raw = value.get("pinnedWidgets")
    has_installed = "installed" in desktop_raw or "installed" in value
    has_pinned_widgets = "pinnedWidgets" in desktop_raw or "pinnedWidgets" in value
    has_pinned_applications = "pinnedApplications" in desktop_raw or "pinnedApplications" in value
    installed = {
        "apps": _dedupe_text_list(installed_source.get("apps") if isinstance(installed_source, dict) else []),
        "widgets": _dedupe_text_list(installed_source.get("widgets") if isinstance(installed_source, dict) else []),
        "removedApps": _dedupe_text_list(
            installed_source.get("removedApps") if isinstance(installed_source, dict) else []
        ),
        "removedWidgets": _dedupe_text_list(
            installed_source.get("removedWidgets") if isinstance(installed_source, dict) else []
        ),
    }
    pinned_widgets_source = desktop_raw.get("pinnedWidgets") if "pinnedWidgets" in desktop_raw else legacy_pinned_raw
    pinned_widgets = _normalize_overlay_widget_list(pinned_widgets_source)
    pinned_applications_source = (
        desktop_raw.get("pinnedApplications")
        if "pinnedApplications" in desktop_raw
        else value.get("pinnedApplications")
    )
    pinned_applications = _clone_overlay_text_list(pinned_applications_source)
    legacy_icon_order_raw = value.get("iconOrder")
    legacy_widget_order_raw = value.get("widgetOrder")
    icon_order_source = desktop_raw.get("iconOrder") if "iconOrder" in desktop_raw else legacy_icon_order_raw
    widget_order_source = desktop_raw.get("widgetOrder") if "widgetOrder" in desktop_raw else legacy_widget_order_raw
    has_icon_order = "iconOrder" in desktop_raw or "iconOrder" in value
    has_widget_order = "widgetOrder" in desktop_raw or "widgetOrder" in value
    icon_order = _clone_overlay_text_list(icon_order_source)
    widget_order = _clone_overlay_text_list(widget_order_source)
    legacy_hidden_sections_raw = value.get("hiddenSections")
    hidden_sections_source = (
        desktop_raw.get("hiddenSections") if "hiddenSections" in desktop_raw else legacy_hidden_sections_raw
    )
    has_hidden_sections = "hiddenSections" in desktop_raw or "hiddenSections" in value
    hidden_sections = _clone_overlay_text_list(hidden_sections_source)
    overlay: dict[str, Any] = {}
    desktop: dict[str, Any] = {}
    workspace_raw = value.get("workspace") if isinstance(value.get("workspace"), dict) else {}
    home_scenario_ref_source = (
        workspace_raw.get("homeScenarioRef")
        if "homeScenarioRef" in workspace_raw
        else value.get("homeScenarioRef")
    )
    home_scenario_ref = _normalize_home_scenario_ref(home_scenario_ref_source)
    has_current_scenario = (
        "currentScenario" in workspace_raw
        or "current_scenario" in workspace_raw
        or "currentScenario" in value
        or "current_scenario" in value
    )
    current_scenario_source = (
        workspace_raw.get("currentScenario")
        if "currentScenario" in workspace_raw
        else workspace_raw.get("current_scenario")
        if "current_scenario" in workspace_raw
        else value.get("currentScenario")
        if "currentScenario" in value
        else value.get("current_scenario")
    )
    current_scenario = _normalize_current_scenario(current_scenario_source)
    if has_installed or installed["apps"] or installed["widgets"] or installed["removedApps"] or installed["removedWidgets"]:
        desktop["installed"] = installed
    if has_pinned_widgets or pinned_widgets:
        desktop["pinnedWidgets"] = pinned_widgets
    if has_pinned_applications or pinned_applications:
        desktop["pinnedApplications"] = pinned_applications
    if has_icon_order or icon_order:
        desktop["iconOrder"] = icon_order
    if has_widget_order or widget_order:
        desktop["widgetOrder"] = widget_order
    if has_hidden_sections or hidden_sections:
        desktop["hiddenSections"] = hidden_sections
    if "iconMediaOverrides" in desktop_raw:
        desktop["iconMediaOverrides"] = _clone_overlay_json_dict(desktop_raw["iconMediaOverrides"])
    if desktop:
        overlay["desktop"] = desktop
    workspace_overlay: dict[str, Any] = {}
    if home_scenario_ref:
        workspace_overlay["homeScenarioRef"] = home_scenario_ref
    if has_current_scenario:
        workspace_overlay["currentScenario"] = current_scenario or ""
    if workspace_overlay:
        overlay["workspace"] = workspace_overlay
    return overlay


def _encode_normalized_ui_overlay_json(overlay: dict[str, Any]) -> Optional[str]:
    if not overlay:
        return None
    return json.dumps(overlay, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _encode_ui_overlay_json(value: Any) -> Optional[str]:
    return _encode_normalized_ui_overlay_json(_normalize_ui_overlay_payload(value))


def _decode_ui_overlay_json(value: Any) -> dict[str, Any]:
    token = _normalize_optional_text(value)
    if not token:
        return {}
    try:
        payload = json.loads(token)
    except Exception:
        return {}
    return _normalize_ui_overlay_payload(payload)


def _normalize_kind(value: Any) -> Optional[str]:
    token = str(value or "").strip().lower()
    if token in (KIND_WORKSPACE, KIND_DEV):
        return token
    return None


def _is_dev_workspace_id(value: Any) -> bool:
    token = str(value or "").strip().lower()
    default_dev_id = str(dev_webspace_id() or "").strip().lower()
    return bool(token and (token == default_dev_id or token.endswith("-dev")))


def _infer_kind(workspace_id: str, display_name: Optional[str], kind: Optional[str]) -> str:
    explicit = _normalize_kind(kind)
    if explicit:
        return explicit
    # Compatibility only for manifests created before kind was persisted.
    # The suffix classifies a legacy row; it never establishes a relation.
    if _is_dev_workspace_id(workspace_id):
        return KIND_DEV
    if _is_dev_display_name(display_name):
        return KIND_DEV
    return KIND_WORKSPACE


def _normalize_source_mode(value: Any) -> Optional[str]:
    token = str(value or "").strip().lower()
    if token in (SOURCE_MODE_WORKSPACE, SOURCE_MODE_DEV):
        return token
    return None


def _infer_source_mode(source_mode: Optional[str], *, kind: str) -> str:
    if kind == KIND_DEV:
        return SOURCE_MODE_DEV
    explicit = _normalize_source_mode(source_mode)
    if explicit:
        return explicit
    return SOURCE_MODE_WORKSPACE


def _default_display_name(workspace_id: str, *, kind: str) -> str:
    token = str(workspace_id or "").strip() or default_webspace_id()
    if kind == KIND_DEV:
        return f"DEV: {token}"
    return token


@dataclass(slots=True)
class WebspaceManifest:
    workspace_id: str
    path: str
    created_at: int
    display_name: Optional[str] = None
    kind: Optional[str] = None
    home_scenario: Optional[str] = None
    source_mode: Optional[str] = None
    owner_scope: Optional[str] = None
    profile_scope: Optional[str] = None
    device_binding: Optional[str] = None
    ui_overlay_json: Optional[str] = None
    selection_revision: Optional[str] = field(default=None, compare=False, repr=False)

    @property
    def effective_kind(self) -> str:
        return _infer_kind(self.workspace_id, self.display_name, self.kind)

    @property
    def is_dev(self) -> bool:
        return self.effective_kind == KIND_DEV

    @property
    def effective_source_mode(self) -> str:
        return _infer_source_mode(self.source_mode, kind=self.effective_kind)

    @property
    def effective_home_scenario(self) -> str:
        token = _normalize_optional_text(self.home_scenario)
        return token or DEFAULT_HOME_SCENARIO

    @property
    def title(self) -> str:
        token = _normalize_optional_text(self.display_name)
        if token:
            return token
        return _default_display_name(self.workspace_id, kind=self.effective_kind)

    def with_defaults(self) -> "WebspaceManifest":
        return self._with_normalized_overlay_defaults(
            _encode_normalized_ui_overlay_json(self.ui_overlay)
        )

    def _with_normalized_overlay_defaults(self, canonical_json: Optional[str]) -> "WebspaceManifest":
        # Owner rows already passed through the same canonical normalizer.
        # Project defaults without decoding/deep-copying/encoding that tree
        # a second time. Direct manifests still use with_defaults().
        return WebspaceManifest(
            workspace_id=self.workspace_id,
            path=str(ystore_path_for_webspace(self.workspace_id)),
            created_at=self.created_at,
            display_name=self.title,
            kind=self.effective_kind,
            home_scenario=self.home_scenario,
            source_mode=self.effective_source_mode,
            owner_scope=_normalize_optional_text(self.owner_scope),
            profile_scope=_normalize_optional_text(self.profile_scope),
            device_binding=_normalize_optional_text(self.device_binding),
            ui_overlay_json=canonical_json,
            selection_revision=self.selection_revision,
        )

    @property
    def ui_overlay(self) -> dict[str, Any]:
        return _decode_ui_overlay_json(self.ui_overlay_json)

    @property
    def workspace_overlay(self) -> dict[str, Any]:
        # ui_overlay returns a fresh normalized tree, so a second
        # normalization or defensive copy of its sections is redundant.
        return self.ui_overlay.get("workspace", {})

    @property
    def desktop_overlay(self) -> dict[str, Any]:
        return self.ui_overlay.get("desktop", {})

    @property
    def installed_overlay(self) -> dict[str, list[str]]:
        return self.desktop_overlay.get("installed", {
            "apps": [], "widgets": [], "removedApps": [], "removedWidgets": [],
        })

    @property
    def pinned_widgets_overlay(self) -> list[dict[str, Any]]:
        return self.desktop_overlay.get("pinnedWidgets", [])

    @property
    def pinned_applications_overlay(self) -> list[str]:
        return self.desktop_overlay.get("pinnedApplications", [])

    @property
    def topbar_overlay(self) -> list[Any]:
        return self.desktop_overlay.get("topbar", [])

    @property
    def page_schema_overlay(self) -> dict[str, Any]:
        return self.desktop_overlay.get("pageSchema", {})

    @property
    def icon_order_overlay(self) -> list[str]:
        return self.desktop_overlay.get("iconOrder", [])

    @property
    def widget_order_overlay(self) -> list[str]:
        return self.desktop_overlay.get("widgetOrder", [])

    @property
    def hidden_sections_overlay(self) -> list[str]:
        return self.desktop_overlay.get("hiddenSections", [])

    @property
    def home_scenario_ref_overlay(self) -> dict[str, Any]:
        return self.workspace_overlay.get("homeScenarioRef", {})

    @property
    def current_scenario_overlay(self) -> Optional[str]:
        return self.workspace_overlay.get("currentScenario") or None

    @property
    def has_installed_overlay(self) -> bool:
        return "installed" in self.desktop_overlay

    @property
    def has_pinned_widgets_overlay(self) -> bool:
        return "pinnedWidgets" in self.desktop_overlay

    @property
    def has_pinned_applications_overlay(self) -> bool:
        return "pinnedApplications" in self.desktop_overlay

    @property
    def has_topbar_overlay(self) -> bool:
        return "topbar" in self.desktop_overlay

    @property
    def has_page_schema_overlay(self) -> bool:
        return "pageSchema" in self.desktop_overlay

    @property
    def has_icon_order_overlay(self) -> bool:
        return "iconOrder" in self.desktop_overlay

    @property
    def has_widget_order_overlay(self) -> bool:
        return "widgetOrder" in self.desktop_overlay

    @property
    def has_hidden_sections_overlay(self) -> bool:
        return "hiddenSections" in self.desktop_overlay

    @property
    def has_home_scenario_ref_overlay(self) -> bool:
        return "homeScenarioRef" in self.workspace_overlay

    @property
    def has_current_scenario_overlay(self) -> bool:
        return "currentScenario" in self.workspace_overlay

    @property
    def has_ui_overlay(self) -> bool:
        return bool(self.ui_overlay)


# Backward-compatible name used by current callers.
WorkspaceRow = WebspaceManifest


def _row_from_db(row: tuple[Any, ...], *, apply_defaults: bool = True) -> WebspaceManifest:
    manifest = WebspaceManifest(
        workspace_id=str(row[0]),
        path=str(row[1]),
        created_at=int(row[2]),
        display_name=_normalize_optional_text(row[3]),
        kind=_normalize_kind(row[4]),
        home_scenario=_normalize_optional_text(row[5]),
        source_mode=_normalize_source_mode(row[6]),
        owner_scope=_normalize_optional_text(row[7]),
        profile_scope=_normalize_optional_text(row[8]),
        device_binding=_normalize_optional_text(row[9]),
        ui_overlay_json=_encode_normalized_ui_overlay_json(_decode_ui_overlay_json(row[10])),
        selection_revision=_normalize_optional_text(row[11]),
    )
    return manifest._with_normalized_overlay_defaults(manifest.ui_overlay_json) if apply_defaults else manifest


def _persist_manifest_defaults(
    con,
    manifest: WebspaceManifest,
    *,
    normalized: WebspaceManifest,
    observed_row: tuple[Any, ...],
) -> WebspaceManifest:
    if not _manifest_differs_from_normalized(manifest, normalized):
        return normalized
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    row = con.execute(
        f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?", (manifest.workspace_id,),
    ).fetchone()
    if row is None:
        raise WorkspaceDeletedError(f"workspace_deleted:{manifest.workspace_id}")
    if row != observed_row:
        manifest = _row_from_db(row, apply_defaults=False)
        normalized = manifest._with_normalized_overlay_defaults(manifest.ui_overlay_json)
        if not _manifest_differs_from_normalized(manifest, normalized):
            return normalized
    con.execute(
        """
        UPDATE y_workspaces
        SET path=?, display_name=?, kind=?, home_scenario=?, source_mode=?,
            owner_scope=?, profile_scope=?, device_binding=?, ui_overlay_json=?
        WHERE workspace_id=?
        """,
        (
            normalized.path,
            normalized.display_name,
            normalized.kind,
            manifest.home_scenario,
            normalized.source_mode,
            normalized.owner_scope,
            normalized.profile_scope,
            normalized.device_binding,
            normalized.ui_overlay_json,
            manifest.workspace_id,
        ),
    )
    revision = con.execute("SELECT selection_revision FROM y_workspaces WHERE workspace_id=?",
                           (manifest.workspace_id,)).fetchone()[0]
    return replace(normalized, selection_revision=revision)


def _manifest_differs_from_normalized(
    manifest: WebspaceManifest,
    normalized: WebspaceManifest,
) -> bool:
    return any(
        (
            manifest.path != normalized.path,
            manifest.display_name != normalized.display_name,
            manifest.kind != normalized.kind,
            manifest.source_mode != normalized.source_mode,
            manifest.owner_scope != normalized.owner_scope,
            manifest.profile_scope != normalized.profile_scope,
            manifest.device_binding != normalized.device_binding,
            manifest.ui_overlay_json != normalized.ui_overlay_json,
        )
    )


def _workspace_schema_identity(con: sqlite3.Connection) -> str:
    try:
        rows = con.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        rows = []
    for row in rows:
        if len(row) < 3 or str(row[1] or "") != "main":
            continue
        raw_path = str(row[2] or "").strip()
        if raw_path:
            try:
                # SQLite reports the actual main database address. A lexical
                # address plus its followed file identity detects replacement
                # without a second expensive realpath walk on Windows.
                address = os.path.normcase(os.path.abspath(raw_path))
                stat = os.stat(raw_path)
                inode = int(getattr(stat, "st_ino", 0) or 0)
                device = int(getattr(stat, "st_dev", 0) or 0)
                return f"{address}::{device}:{inode}" if inode else address
            except OSError:
                return raw_path
    return f"connection:{id(con)}"


def _workspace_schema_warn_ms() -> float:
    try:
        return max(0.0, float(os.getenv("ADAOS_WORKSPACE_SCHEMA_WARN_MS", "250") or "250"))
    except (TypeError, ValueError):
        return 250.0


def workspace_persistence_diagnostics_snapshot() -> dict[str, Any]:
    with _WORKSPACE_SCHEMA_LOCK:
        pending_rows = [
            *_PENDING_CURRENT_SCENARIO_OVERLAYS.values(),
            *_INFLIGHT_CURRENT_SCENARIO_OVERLAYS.values(),
        ]
        oldest_pending_at = min((item.requested_at for item in pending_rows), default=None)
        return {
            "schema": "adaos.workspace_persistence.diagnostics.v1",
            **dict(_WORKSPACE_PERSISTENCE_DIAGNOSTICS),
            "ensured_database_total": len(_ENSURED_WORKSPACE_SCHEMA_REVISIONS),
            "overlay_pending_total": len(
                set(_PENDING_CURRENT_SCENARIO_OVERLAYS) | set(_INFLIGHT_CURRENT_SCENARIO_OVERLAYS)
            ),
            "overlay_queued_total": len(_PENDING_CURRENT_SCENARIO_OVERLAYS),
            "overlay_inflight_total": len(_INFLIGHT_CURRENT_SCENARIO_OVERLAYS),
            "overlay_oldest_pending_age_s": (
                round(max(0.0, time.time() - oldest_pending_at), 3)
                if oldest_pending_at is not None
                else None
            ),
            "overlay_worker_alive": bool(
                _CURRENT_SCENARIO_OVERLAY_WORKER is not None
                and _CURRENT_SCENARIO_OVERLAY_WORKER.is_alive()
            ),
        }


def _ensure_placement_cleanup_schema(con: sqlite3.Connection) -> None:
    # The trigger co-commits the work with the tombstone even for a writer
    # that still uses the original tombstone schema.
    con.execute("SAVEPOINT workspace_placement_cleanup_schema")
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS y_workspace_placement_cleanup(
            request_id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL UNIQUE
        )""")
        initialized = con.execute("""SELECT 1 FROM sqlite_master
            WHERE type='trigger' AND name='workspace_enqueue_placement_cleanup'""").fetchone()
        con.execute("""CREATE TRIGGER IF NOT EXISTS workspace_enqueue_placement_cleanup
            AFTER INSERT ON y_workspace_tombstones BEGIN
                INSERT OR IGNORE INTO y_workspace_placement_cleanup(workspace_id) VALUES(NEW.workspace_id);
            END""")
        con.execute("""CREATE TRIGGER IF NOT EXISTS workspace_cancel_placement_cleanup
            AFTER DELETE ON y_workspace_tombstones BEGIN
                DELETE FROM y_workspace_placement_cleanup WHERE workspace_id=OLD.workspace_id;
            END""")
        if initialized is None:
            con.execute("""INSERT OR IGNORE INTO y_workspace_placement_cleanup(workspace_id)
                SELECT workspace_id FROM y_workspace_tombstones ORDER BY deleted_at, workspace_id""")
    except sqlite3.Error:
        con.execute("ROLLBACK TO workspace_placement_cleanup_schema")
        raise
    finally:
        con.execute("RELEASE workspace_placement_cleanup_schema")


def _apply_workspace_schema(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS y_workspaces(
            workspace_id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            display_name TEXT,
            kind TEXT,
            home_scenario TEXT,
            source_mode TEXT,
            owner_scope TEXT,
            profile_scope TEXT,
            device_binding TEXT,
            ui_overlay_json TEXT,
            selection_revision TEXT
        )
        """
    )
    con.execute("CREATE TABLE IF NOT EXISTS y_workspace_tombstones(workspace_id TEXT PRIMARY KEY, deleted_at INTEGER NOT NULL)")
    _ensure_placement_cleanup_schema(con)
    con.execute("""CREATE TRIGGER IF NOT EXISTS prevent_deleted_workspace_recreation
        BEFORE INSERT ON y_workspaces
        WHEN EXISTS(SELECT 1 FROM y_workspace_tombstones WHERE workspace_id=NEW.workspace_id)
        BEGIN SELECT RAISE(ABORT, 'workspace_deleted'); END""")
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(y_workspaces)")}
    except sqlite3.Error:
        cols = set()
    for name, ddl in (
        ("display_name", "TEXT"),
        ("kind", "TEXT"),
        ("home_scenario", "TEXT"),
        ("source_mode", "TEXT"),
        ("owner_scope", "TEXT"),
        ("profile_scope", "TEXT"),
        ("device_binding", "TEXT"),
        ("ui_overlay_json", "TEXT"),
    ):
        if name in cols:
            continue
        try:
            con.execute(f"ALTER TABLE y_workspaces ADD COLUMN {name} {ddl}")
        except sqlite3.OperationalError:
            pass
    if "selection_revision" not in cols:
        try:
            con.execute("ALTER TABLE y_workspaces ADD COLUMN selection_revision TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    # Keep the owner revision valid across old binaries and native updates.
    # Legacy overlay aliases are part of the selection. Desktop presentation
    # fields such as pins and icon order do not advance this revision.
    selector_overlay = (
        "json_extract(CASE WHEN json_valid({row}.ui_overlay_json) "
        "THEN {row}.ui_overlay_json ELSE json_object() END, "
        "'$.workspace', '$.currentScenario', '$.current_scenario', '$.homeScenarioRef')"
    )
    con.execute("""
        CREATE TRIGGER IF NOT EXISTS workspace_selection_revision_on_insert
        AFTER INSERT ON y_workspaces WHEN NEW.selection_revision IS NULL
        BEGIN
            UPDATE y_workspaces SET selection_revision=lower(hex(randomblob(16))) WHERE workspace_id=NEW.workspace_id;
        END
    """)
    con.execute(f"""
        CREATE TRIGGER IF NOT EXISTS workspace_selection_revision_on_update
        AFTER UPDATE OF home_scenario, ui_overlay_json, kind, source_mode,
            owner_scope, profile_scope, device_binding ON y_workspaces
        WHEN NEW.selection_revision IS OLD.selection_revision AND (
            NEW.home_scenario IS NOT OLD.home_scenario OR NEW.kind IS NOT OLD.kind OR
            NEW.source_mode IS NOT OLD.source_mode OR NEW.owner_scope IS NOT OLD.owner_scope OR
            NEW.profile_scope IS NOT OLD.profile_scope OR NEW.device_binding IS NOT OLD.device_binding OR
            {selector_overlay.format(row='NEW')} IS NOT {selector_overlay.format(row='OLD')}
        )
        BEGIN
            UPDATE y_workspaces SET selection_revision=lower(hex(randomblob(16))) WHERE workspace_id=NEW.workspace_id;
        END
    """)
    if con.execute("SELECT 1 FROM y_workspaces WHERE selection_revision IS NULL LIMIT 1").fetchone():
        con.execute("UPDATE y_workspaces SET selection_revision=lower(hex(randomblob(16))) WHERE selection_revision IS NULL")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS workspace_catalog_state(
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            version INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    con.execute(
        """
        INSERT OR IGNORE INTO workspace_catalog_state(singleton, version, updated_at)
        VALUES(1, 0, 0)
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS y_workspace_creation_audit(
            workspace_id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            origin_json TEXT NOT NULL
        )
        """
    )


def _ensure_schema(con: sqlite3.Connection) -> None:
    identity = _workspace_schema_identity(con)
    cache_key = (identity, _WORKSPACE_SCHEMA_REVISION)
    wait_started = time.perf_counter()
    with _WORKSPACE_SCHEMA_LOCK:
        wait_ms = (time.perf_counter() - wait_started) * 1000.0
        diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
        diagnostics["schema_ensure_total"] = int(diagnostics.get("schema_ensure_total") or 0) + 1
        diagnostics["last_schema_identity"] = identity
        diagnostics["last_schema_wait_ms"] = round(wait_ms, 3)
        diagnostics["max_schema_wait_ms"] = round(
            max(float(diagnostics.get("max_schema_wait_ms") or 0.0), wait_ms),
            3,
        )
        if cache_key in _ENSURED_WORKSPACE_SCHEMA_REVISIONS:
            diagnostics["schema_cache_hit_total"] = int(diagnostics.get("schema_cache_hit_total") or 0) + 1
            return

        apply_started = time.perf_counter()
        try:
            _apply_workspace_schema(con)
            # Publish schema changes before another connection observes the cache.
            con.commit()
        except sqlite3.OperationalError as exc:
            diagnostics["last_schema_error"] = f"{type(exc).__name__}: {exc}"
            diagnostics["last_schema_error_at"] = time.time()
            if "locked" in str(exc).lower():
                diagnostics["schema_lock_error_total"] = int(diagnostics.get("schema_lock_error_total") or 0) + 1
            raise

        apply_ms = (time.perf_counter() - apply_started) * 1000.0
        _ENSURED_WORKSPACE_SCHEMA_REVISIONS.add(cache_key)
        diagnostics["schema_apply_total"] = int(diagnostics.get("schema_apply_total") or 0) + 1
        diagnostics["last_schema_apply_ms"] = round(apply_ms, 3)
        diagnostics["max_schema_apply_ms"] = round(
            max(float(diagnostics.get("max_schema_apply_ms") or 0.0), apply_ms),
            3,
        )
        diagnostics["last_schema_error"] = ""
        diagnostics["last_schema_error_at"] = None
        warn_ms = _workspace_schema_warn_ms()
        if wait_ms >= warn_ms or apply_ms >= warn_ms:
            _log.warning(
                "workspace schema ensure slow identity=%s revision=%s wait_ms=%.3f apply_ms=%.3f",
                identity,
                _WORKSPACE_SCHEMA_REVISION,
                wait_ms,
                apply_ms,
            )


def _bump_workspace_catalog_version(con, *, observed_version: int | None = None) -> int:
    import time as _time

    updated_at = int(_time.time() * 1000)
    # A confirmed selector already observes the catalog witness in its
    # addressed manifest read under the same writer transaction. Do not
    # read the singleton a second time or silently repair a missing cut.
    predicate = "singleton=1" if observed_version is None else "singleton=1 AND version=?"
    args = (updated_at,) if observed_version is None else (updated_at, observed_version)
    cursor = con.execute(
        f"""
        UPDATE workspace_catalog_state
        SET version=version + 1, updated_at=?
        WHERE {predicate}
        """,
        args,
    )
    if observed_version is not None:
        if cursor.rowcount != 1:
            raise sqlite3.OperationalError("workspace_catalog_state_changed")
        return observed_version + 1
    row = con.execute(
        "SELECT version FROM workspace_catalog_state WHERE singleton=1"
    ).fetchone()
    return int(row[0] if row else 0)


def _delete_workspace_relations(con, workspace_id: str | None = None) -> None:
    relation_table = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='webspace_relations'"
    ).fetchone()
    if relation_table is None:
        return
    if workspace_id is None:
        con.execute("DELETE FROM webspace_relations")
        return
    con.execute(
        "DELETE FROM webspace_relations WHERE source_webspace_id=? OR target_webspace_id=?",
        (workspace_id, workspace_id),
    )


def workspace_catalog_version() -> int:
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        row = con.execute(
            "SELECT version FROM workspace_catalog_state WHERE singleton=1"
        ).fetchone()
    return int(row[0] if row else 0)


def get_workspace_kind(workspace_id: str) -> str | None:
    """Observe the current classification; never initialize/mutate its owner.

    A missing row or not-yet-prepared legacy schema has no classification.
    Workspace startup/manifest commands own schema admission and repair.
    """
    workspace_id = _normalize_workspace_id(workspace_id)
    sql = get_ctx().sql
    statement = "SELECT display_name, kind FROM y_workspaces WHERE workspace_id=?"
    read = getattr(sql, "fetch_readonly", None)
    try:
        if callable(read):
            rows = read(statement, (workspace_id,))
            row = rows[0] if rows else None
        else:
            with sql.connect(read_only=True) as con:
                row = con.execute(statement, (workspace_id,)).fetchone()
    except FileNotFoundError as exc:
        raise sqlite3.OperationalError("workspace_catalog_unavailable") from exc
    except sqlite3.OperationalError as exc:
        if str(exc).lower() not in {"no such table: y_workspaces", "no such column: kind",
                                   "no such column: display_name"}:
            raise
        return None
    return _infer_kind(workspace_id, row[0], row[1]) if row is not None else None


def existing_workspace_ids(workspace_ids: Iterable[str]) -> set[str]:
    """Cheap read-only existence observation, never materialize a desktop.

    Admission does not need UI overlays, schema maintenance or manifest
    normalization. Keep it independent of the workspace writer gate.
    Return the requested identifiers whose normalized catalog IDs exist.
    """
    targets = {str(value): _normalize_workspace_id(value) for value in workspace_ids}
    if not targets:
        return set()
    ids = tuple(dict.fromkeys(targets.values()))
    found: set[str] = set()
    with get_ctx().sql.connect(read_only=True) as con:
        try:
            for offset in range(0, len(ids), 128):
                chunk = ids[offset:offset + 128]
                placeholders = ",".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT workspace_id FROM y_workspaces WHERE workspace_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                found.update(row[0] for row in rows)
        except sqlite3.OperationalError as exc:
            if "no such table: y_workspaces" not in str(exc).lower():
                raise
            return set()
    return {original for original, normalized in targets.items() if normalized in found}


def workspace_exists(workspace_id: str) -> bool:
    sql = get_ctx().sql
    read = getattr(sql, "fetch_readonly", None)
    if not callable(read):
        return bool(existing_workspace_ids((workspace_id,)))
    normalized_id = _normalize_workspace_id(workspace_id)
    try:
        return bool(read("SELECT 1 FROM y_workspaces WHERE workspace_id=?", (normalized_id,)))
    except sqlite3.OperationalError as exc:
        if "no such table: y_workspaces" not in str(exc).lower():
            raise
        return False


def observe_workspace_manifest(workspace_id: str) -> Optional[WebspaceManifest]:
    """Current addressed owner read without schema/default persistence.

    The same manifest defaults are projected in memory; commands and startup
    own their durable normalization. An unavailable current schema is not a
    request-time authorization to initialize or repair the catalog.
    """
    workspace_id = _normalize_workspace_id(workspace_id)
    sql = get_ctx().sql
    statement = f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?"
    read = getattr(sql, "fetch_readonly", None)
    if callable(read):
        try:
            rows = read(statement, (workspace_id,))
        except FileNotFoundError as exc:
            raise sqlite3.OperationalError("workspace_catalog_unavailable") from exc
        row = rows[0] if rows else None
    else:
        with sql.connect(read_only=True) as con:
            row = con.execute(statement, (workspace_id,)).fetchone()
    return _row_from_db(row) if row is not None else None


def effective_application_pins(desktop_overlay: dict[str, Any]) -> list[str]:
    """Use legacy installed identities until Home has an explicit pin list."""
    if "pinnedApplications" in desktop_overlay:
        return desktop_overlay["pinnedApplications"]
    return desktop_overlay.get("installed", {}).get("apps", [])


def application_pin_digest(pins: Iterable[str]) -> str:
    from adaos.domain.artifact_release import canonical_payload_digest

    return canonical_payload_digest(sorted(set(pins)))


def observe_workspace_application_pin_digest(workspace_id: str) -> str:
    row = observe_workspace_manifest(workspace_id)
    return application_pin_digest(effective_application_pins(row.desktop_overlay if row else {}))


def get_workspace(workspace_id: str) -> Optional[WebspaceManifest]:
    workspace_id = _normalize_workspace_id(workspace_id)
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        cur = con.execute(
            f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?",
            (workspace_id,),
        )
        row = cur.fetchone()
        manifest = None
        if row:
            raw_manifest = _row_from_db(row, apply_defaults=False)
            normalized = raw_manifest._with_normalized_overlay_defaults(raw_manifest.ui_overlay_json)
            dirty = _manifest_differs_from_normalized(raw_manifest, normalized)
            manifest = _persist_manifest_defaults(
                con,
                raw_manifest,
                normalized=normalized,
                observed_row=row,
            )
            if dirty:
                _bump_workspace_catalog_version(con)
                con.commit()
    if not row:
        return None
    return manifest


def list_workspaces() -> List[WebspaceManifest]:
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        cur = con.execute(
            f"SELECT {_ROW_SELECT} FROM y_workspaces ORDER BY created_at"
        )
        rows = []
        dirty = False
        for db_row in cur.fetchall():
            manifest = _row_from_db(db_row, apply_defaults=False)
            normalized = manifest._with_normalized_overlay_defaults(manifest.ui_overlay_json)
            if _manifest_differs_from_normalized(manifest, normalized):
                dirty = True
            rows.append(
                _persist_manifest_defaults(con, manifest, normalized=normalized, observed_row=db_row)
            )
        if dirty:
            _bump_workspace_catalog_version(con)
            con.commit()
    if not rows:
        rows = [ensure_workspace(default_webspace_id())]
    return _dedupe_manifest_rows(rows)


@dataclass(frozen=True, slots=True)
class WorkspaceCatalogObservation:
    manifests: tuple[WebspaceManifest, ...]
    # Only an unrestricted owner catalog reads its global legacy version.
    owner_version: int | None = None
    preview_purposes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkspaceDescriptor:
    """Stable public catalog fields, not a full manifest or runtime state."""

    id: str
    title: str
    created_at: int
    kind: str
    home_scenario: str
    source_mode: str


class WorkspaceCatalogBoundExceeded(ValueError):
    """A bounded descriptor observation cannot certify the full visible cut."""


def _catalog_rows_in_cut(con, columns: str, workspace_ids: tuple[str, ...] | None,
                         *, max_records: int | None = None):
    """Addressed SQL owner rows; columns are chosen only by this module."""
    base = f"SELECT {columns} FROM y_workspaces"
    order = " ORDER BY created_at,workspace_id"
    rows = []
    if workspace_ids is None:
        chunks = (None,)
    else:
        chunks = (workspace_ids[offset:offset + 128] for offset in range(0, len(workspace_ids), 128))
    for chunk in chunks:
        where = "" if chunk is None else " WHERE workspace_id IN (" + ",".join("?" for _ in chunk) + ")"
        args = tuple(chunk or ())
        bound = ""
        if max_records is not None:
            bound = " LIMIT ?"
            args += (max_records - len(rows) + 1,)
        rows.extend(con.execute(base + where + order + bound, args).fetchall())
        if max_records is not None and len(rows) > max_records:
            raise WorkspaceCatalogBoundExceeded("workspace_descriptor_scope_too_large")
    if workspace_ids is not None:
        rows.sort(key=lambda row: (row[2], row[0]))
        # A scoped address is exact. Never hydrate a legacy alias merely
        # because normalizing it could produce a different visible ID.
        rows = [row for row in rows if _is_concrete_workspace_id(row[0])
                and _normalize_workspace_id(row[0]) == row[0]]
    return rows


def _catalog_preview_purposes(con, manifests: tuple[WebspaceManifest, ...]) -> dict[str, str]:
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

    return WebspaceRelationshipRegistry.preview_purposes_in_cut(
        con, tuple(row.workspace_id for row in manifests if row.is_dev),
    )


def observe_catalog(workspace_ids: tuple[str, ...] | None = None, *, discoverable: bool = False,
                    owner_version: bool = False) -> WorkspaceCatalogObservation:
    """Passive current manifest catalog, scoped before SQL hydration.

    None denotes unrestricted discovery and () no eligible addresses.
    A read never initializes the default Workspace, repairs schema/defaults,
    or opens YDocs. Discovery/preview topology and the optional legacy
    version use the same native read transaction.
    """
    ids = tuple(dict.fromkeys(workspace_ids)) if workspace_ids is not None else None
    if ids == ():
        return WorkspaceCatalogObservation(())
    with get_ctx().sql.connect(read_only=True) as con:
        con.execute("BEGIN")
        rows = _catalog_rows_in_cut(con, _ROW_SELECT, ids)
        manifests = tuple(_dedupe_manifest_rows(_row_from_db(row, apply_defaults=False) for row in rows))
        purposes = _catalog_preview_purposes(con, manifests) if discoverable else {}
        observed = tuple(row for row in manifests if not row.is_dev or row.workspace_id in purposes) if discoverable else manifests
        version = None
        if owner_version and ids is None:
            row = con.execute("SELECT version FROM workspace_catalog_state WHERE singleton=1").fetchone()
            version = int(row[0] if row else 0)
    return WorkspaceCatalogObservation(observed, version, purposes)


def observe_catalog_manifests(workspace_ids: tuple[str, ...] | None = None) -> List[WebspaceManifest]:
    return list(observe_catalog(workspace_ids).manifests)


def observe_catalog_descriptors(workspace_ids: tuple[str, ...] | None, *,
                                max_records: int) -> tuple[WorkspaceDescriptor, ...]:
    """Bounded stable descriptor view of the same current Workspace owner.

    The storage field mask excludes physical paths, profile/device bindings
    and UI overlay bodies. Preview membership is observed in the same cut.
    The consumer supplies current authorized addresses, then rechecks policy.
    """
    if type(max_records) is not int or max_records < 1:
        raise ValueError("a positive descriptor observation bound is required")
    ids = tuple(dict.fromkeys(workspace_ids)) if workspace_ids is not None else None
    if ids == ():
        return ()
    if ids is not None and len(ids) > max_records:
        raise WorkspaceCatalogBoundExceeded("workspace_descriptor_scope_too_large")
    with get_ctx().sql.connect(read_only=True) as con:
        con.execute("BEGIN")
        # Compatible shape for the same manifest normalization/classification
        # helpers, but none of the excluded owner fields are read from SQL.
        rows = _catalog_rows_in_cut(
            con, "workspace_id,'' AS path,created_at,display_name,kind,home_scenario,source_mode,"
                 "NULL AS owner_scope,NULL AS profile_scope,NULL AS device_binding,NULL AS ui_overlay_json,"
                 "NULL AS selection_revision",
            ids, max_records=max_records,
        )
        manifests = tuple(_dedupe_manifest_rows(_row_from_db(row, apply_defaults=False) for row in rows))
        previews = _catalog_preview_purposes(con, manifests)
        descriptors = tuple(WorkspaceDescriptor(row.workspace_id, row.title, row.created_at,
                            row.effective_kind, row.effective_home_scenario, row.effective_source_mode)
                            for row in manifests if not row.is_dev or row.workspace_id in previews)
    return tuple(sorted(descriptors, key=lambda row: row.id))


def normalize_workspaces() -> int:
    """
    Persist inferred manifest defaults for existing rows without changing
    legacy ``home_scenario`` semantics.

    Returns the number of rows that required normalization.
    """
    sql = get_ctx().sql
    updated = 0
    with sql.connect() as con:
        _ensure_schema(con)
        cur = con.execute(f"SELECT {_ROW_SELECT} FROM y_workspaces ORDER BY created_at")
        for db_row in cur.fetchall():
            manifest = _row_from_db(db_row, apply_defaults=False)
            normalized = manifest._with_normalized_overlay_defaults(manifest.ui_overlay_json)
            if not _manifest_differs_from_normalized(manifest, normalized):
                continue
            _persist_manifest_defaults(con, manifest, normalized=normalized, observed_row=db_row)
            updated += 1
        if updated:
            _bump_workspace_catalog_version(con)
            con.commit()
    return updated


class WorkspaceDeletedError(ValueError):
    """A retired identity cannot be recreated by stale runtime work."""


class WorkspaceSelectionRecoveryUnavailable(RuntimeError):
    """The Workspace selection has an unresolved durable receipt."""


class _WorkspaceSelectionChanged(RuntimeError):
    """The recorded selection has been superseded at an owner boundary."""


def ensure_workspace(workspace_id: str, *, _preview_reopen: tuple[str, int] | None = None) -> WebspaceManifest:
    """
    Ensure a workspace row exists and return it. The associated Yjs store
    path is derived from the current ctx paths.
    """
    workspace_id = _require_concrete_workspace_id(workspace_id)
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        if con.execute("SELECT 1 FROM y_workspace_tombstones WHERE workspace_id=?", (workspace_id,)).fetchone():
            if _preview_reopen is None:
                raise WorkspaceDeletedError(f"workspace_deleted:{workspace_id}")
            from adaos.services.workspaces.relations import WebspaceRelationshipRegistry, preview_webspace_id

            relation = WebspaceRelationshipRegistry(sql).require_preview_target(workspace_id)
            if ((relation.relation_id, relation.generation) != _preview_reopen or preview_webspace_id(relation.source_webspace_id) != workspace_id
                    or ystore_path_for_webspace(workspace_id).exists()):
                raise WorkspaceDeletedError(f"preview_reopen_not_ready:{workspace_id}")
            con.execute("DELETE FROM y_workspace_tombstones WHERE workspace_id=?", (workspace_id,))
        cur = con.execute(
            f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?",
            (workspace_id,),
        )
        row = cur.fetchone()
        if row:
            raw_manifest = _row_from_db(row, apply_defaults=False)
            normalized = raw_manifest._with_normalized_overlay_defaults(raw_manifest.ui_overlay_json)
            dirty = _manifest_differs_from_normalized(raw_manifest, normalized)
            manifest = _persist_manifest_defaults(
                con,
                raw_manifest,
                normalized=normalized,
                observed_row=row,
            )
            if dirty:
                _bump_workspace_catalog_version(con)
                con.commit()
            return manifest

        p: Path = ystore_path_for_webspace(workspace_id)
        import time as _time

        created_at = int(_time.time() * 1000)
        caller = sys._getframe(1)
        origin = {
            "schema": "adaos.webspace.creation_origin.v1",
            "module": str(caller.f_globals.get("__name__") or "")[:240],
            "function": caller.f_code.co_name[:240],
        }
        from adaos.sdk.io.context import get_current_meta

        meta = get_current_meta()
        for key in ("turn_trace_id", "source_message_id"):
            if meta.get(key):
                origin[key] = str(meta[key])[:240]
        # Retain the allocating code path, even when INFO logs are disabled.
        # No prompt, credentials or arbitrary request metadata enter this audit.
        con.execute(
            "INSERT OR REPLACE INTO y_workspace_creation_audit VALUES (?,?,?)",
            (workspace_id, created_at, json.dumps(origin, separators=(",", ":"))),
        )
        inferred_kind = _infer_kind(workspace_id, None, None)
        if inferred_kind == KIND_DEV:
            from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

            WebspaceRelationshipRegistry(sql).require_preview_target(workspace_id)
        display_name = _default_display_name(workspace_id, kind=inferred_kind)
        selection_revision = uuid4().hex
        con.execute(
            """
            INSERT INTO y_workspaces(
                workspace_id, path, created_at, display_name,
                kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json, selection_revision
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                workspace_id,
                str(p),
                created_at,
                display_name,
                inferred_kind,
                DEFAULT_HOME_SCENARIO,
                _infer_source_mode(None, kind=inferred_kind),
                None,
                None,
                None,
                None,
                selection_revision,
            ),
        )
        _bump_workspace_catalog_version(con)
        con.commit()
        manifest = WebspaceManifest(
            workspace_id=workspace_id,
            path=str(p),
            created_at=created_at,
            display_name=display_name,
            kind=inferred_kind,
            home_scenario=DEFAULT_HOME_SCENARIO,
            source_mode=_infer_source_mode(None, kind=inferred_kind),
            owner_scope=None,
            profile_scope=None,
            device_binding=None,
            ui_overlay_json=None,
            selection_revision=selection_revision,
        )
        _emit_workspace_event("workspace.created", manifest)
        return manifest


def set_workspace_manifest(
    workspace_id: str,
    *,
    display_name: Any = _UNSET,
    kind: Any = _UNSET,
    home_scenario: Any = _UNSET,
    source_mode: Any = _UNSET,
    owner_scope: Any = _UNSET,
    profile_scope: Any = _UNSET,
    device_binding: Any = _UNSET,
    ui_overlay_json: Any = _UNSET,
    _patch_ui_overlay: Callable[[dict[str, Any]], None] | None = None,
    _require_existing: bool = False,
) -> WebspaceManifest:
    workspace_id = _require_concrete_workspace_id(workspace_id)
    if kind is not _UNSET and _normalize_kind(kind) == KIND_DEV:
        from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

        WebspaceRelationshipRegistry().require_preview_target(workspace_id)
    if not _require_existing:
        ensure_workspace(workspace_id)
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        con.execute("BEGIN IMMEDIATE")
        # Merge at the native writer cut. A selection or another Desktop
        # field can be committed after the caller first observes the row.
        native = con.execute(
            f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?", (workspace_id,),
        ).fetchone()
        if native is None:
            raise KeyError(f"workspace {workspace_id} not found")
        current = _row_from_db(native)
        title = current.display_name if display_name is _UNSET else _normalize_optional_text(display_name)
        resolved_kind = _infer_kind(workspace_id, title, current.kind if kind is _UNSET else _normalize_kind(kind))
        source = current.source_mode if source_mode is _UNSET else _normalize_source_mode(source_mode)
        next_overlay = current.ui_overlay_json
        if _patch_ui_overlay is not None:
            overlay = current.ui_overlay
            _patch_ui_overlay(overlay)
            next_overlay = _encode_ui_overlay_json(overlay)
        elif ui_overlay_json is not _UNSET:
            next_overlay = _encode_ui_overlay_json(ui_overlay_json)
        updated = replace(
            current,
            display_name=title or _default_display_name(workspace_id, kind=resolved_kind),
            kind=resolved_kind,
            home_scenario=current.home_scenario if home_scenario is _UNSET else _normalize_optional_text(home_scenario),
            source_mode=_infer_source_mode(source, kind=resolved_kind),
            owner_scope=current.owner_scope if owner_scope is _UNSET else _normalize_optional_text(owner_scope),
            profile_scope=current.profile_scope if profile_scope is _UNSET else _normalize_optional_text(profile_scope),
            device_binding=current.device_binding if device_binding is _UNSET else _normalize_optional_text(device_binding),
            ui_overlay_json=next_overlay,
        )
        if updated == current:
            con.commit()
            return current
        con.execute(
            """
            UPDATE y_workspaces
            SET display_name=?, kind=?, home_scenario=?, source_mode=?,
                owner_scope=?, profile_scope=?, device_binding=?, ui_overlay_json=?
            WHERE workspace_id=?
            """,
            (
                updated.display_name,
                updated.kind,
                updated.home_scenario,
                updated.source_mode,
                updated.owner_scope,
                updated.profile_scope,
                updated.device_binding,
                updated.ui_overlay_json,
                workspace_id,
            ),
        )
        revision = con.execute("SELECT selection_revision FROM y_workspaces WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
        updated = replace(updated, selection_revision=revision)
        catalog_version = _bump_workspace_catalog_version(con)
        con.commit()
    _emit_workspace_event("workspace.manifest.changed", updated, catalog_version=catalog_version)
    _emit_application_pin_change(current, updated)
    return updated


def _emit_application_pin_change(before: WebspaceManifest, after: WebspaceManifest) -> None:
    if before.ui_overlay_json == after.ui_overlay_json:
        return
    old_layout, new_layout = before.desktop_overlay, after.desktop_overlay
    pins_changed = set(effective_application_pins(old_layout)) != set(effective_application_pins(new_layout))
    if pins_changed:
        from adaos.services.application_launcher_events import publish_workspace_application_pins_changed

        publish_workspace_application_pins_changed(after.workspace_id)
    if pins_changed or any(old_layout.get(key) != new_layout.get(key) for key in ("iconOrder", "iconMediaOverrides")):
        from adaos.services.application_launcher_events import publish_workspace_application_layout_changed

        publish_workspace_application_layout_changed(after.workspace_id)


class WorkspaceOverlayConflict(ValueError):
    """The observed Workspace ceased to be the requested target before the write."""


def patch_existing_workspace_overlays(
    patches: list[tuple[WebspaceManifest, Callable[[dict[str, Any]], None]]],
) -> None:
    """Apply addressed overlay patches in one transaction on the Workspace owner."""
    if not patches:
        return
    updated: dict[str, tuple[WebspaceManifest, WebspaceManifest]] = {}
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        con.execute("BEGIN IMMEDIATE")
        for observed, patch in patches:
            workspace_id = _require_concrete_workspace_id(observed.workspace_id)
            native = con.execute(
                f"SELECT {_ROW_SELECT} FROM y_workspaces WHERE workspace_id=?", (workspace_id,),
            ).fetchone()
            if native is None:
                raise WorkspaceOverlayConflict(workspace_id)
            current = _row_from_db(native)
            if (current.created_at, current.effective_kind) != (observed.created_at, observed.effective_kind):
                raise WorkspaceOverlayConflict(workspace_id)
            overlay = current.ui_overlay
            patch(overlay)
            next_overlay = _encode_ui_overlay_json(overlay)
            if next_overlay == current.ui_overlay_json:
                continue
            con.execute("UPDATE y_workspaces SET ui_overlay_json=? WHERE workspace_id=?", (next_overlay, workspace_id))
            revision = con.execute("SELECT selection_revision FROM y_workspaces WHERE workspace_id=?", (workspace_id,)).fetchone()[0]
            previous = updated[workspace_id][0] if workspace_id in updated else current
            updated[workspace_id] = (previous, replace(current, ui_overlay_json=next_overlay, selection_revision=revision))
        catalog_version = _bump_workspace_catalog_version(con) if updated else None
        con.commit()
    for before, row in updated.values():
        _emit_workspace_event("workspace.manifest.changed", row, catalog_version=catalog_version)
        _emit_application_pin_change(before, row)


def set_display_name(workspace_id: str, display_name: Optional[str]) -> WebspaceManifest:
    return set_workspace_manifest(workspace_id, display_name=display_name)


def workspace_lifecycle_lock(workspace_id: str, *, timeout_s: float = 10.0):
    from adaos.services.mutation_lock import mutation_lock
    return mutation_lock(Path(str(ystore_path_for_webspace(workspace_id)) + '.lifecycle.lock'), timeout_s=timeout_s)


def is_workspace_deleted(workspace_id: str) -> bool:
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        return con.execute("SELECT 1 FROM y_workspace_tombstones WHERE workspace_id=?",
                           (_normalize_workspace_id(workspace_id),)).fetchone() is not None


def deleted_workspace_ids() -> set[str]:
    """Read the tombstone set once for bulk background reconciliation."""
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        return {
            str(row[0])
            for row in con.execute("SELECT workspace_id FROM y_workspace_tombstones").fetchall()
        }


def pending_workspace_placement_cleanups(*, limit: int) -> tuple[tuple[int, str], ...]:
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        return tuple(con.execute("""SELECT request_id, workspace_id FROM y_workspace_placement_cleanup
            ORDER BY request_id LIMIT ?""", (limit,)).fetchall())


def complete_workspace_placement_cleanup(workspace_id: str) -> None:
    """Clear the current obligation while holding its Workspace lifecycle lock."""
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        con.execute("DELETE FROM y_workspace_placement_cleanup WHERE workspace_id=?", (workspace_id,))


def defer_workspace_placement_cleanup(request_id: int) -> None:
    """Give other deleted Workspaces a turn after this exact request was deferred."""
    with get_ctx().sql.connect() as con:
        _ensure_schema(con)
        row = con.execute("SELECT workspace_id FROM y_workspace_placement_cleanup WHERE request_id=?",
                          (request_id,)).fetchone()
        if row is not None and con.execute("DELETE FROM y_workspace_placement_cleanup WHERE request_id=?",
                                          (request_id,)).rowcount:
            con.execute("INSERT INTO y_workspace_placement_cleanup(workspace_id) VALUES(?)", (row[0],))


def delete_workspace(workspace_id: str) -> None:
    from adaos.services.yjs.sidecar_authority import assert_python_workspace_lifecycle_owner
    with workspace_lifecycle_lock(workspace_id):
        assert_python_workspace_lifecycle_owner(_normalize_workspace_id(workspace_id))
        _delete_workspace_locked(workspace_id)


def _delete_workspace_locked(workspace_id: str) -> None:
    workspace_id = _normalize_workspace_id(workspace_id)
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        cur = con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", (workspace_id,))
        deleted = int(cur.rowcount or 0) > 0
        if deleted:
            con.execute("INSERT OR IGNORE INTO y_workspace_tombstones VALUES (?,?)", (workspace_id, int(time.time() * 1000)))
            _delete_workspace_relations(con, workspace_id)
            _bump_workspace_catalog_version(con)
        con.commit()
    if not deleted:
        return
    _emit_workspace_event("workspace.deleted", workspace_id=workspace_id)
    try:
        path = ystore_path_for_webspace(workspace_id)
        if path.exists():
            path.unlink()
    except Exception:
        pass


def reset_webspaces(rows: Iterable[WorkspaceRow]) -> None:
    from adaos.services.yjs.sidecar_authority import _eligible_webspaces, assert_python_workspace_lifecycle_owner
    for webspace_id in _eligible_webspaces():
        assert_python_workspace_lifecycle_owner(webspace_id)
    normalized_rows = list(rows)
    sql = get_ctx().sql
    with sql.connect() as con:
        _ensure_schema(con)
        con.execute("DELETE FROM y_workspaces")
        _delete_workspace_relations(con)
        con.executemany(
            """
            INSERT INTO y_workspaces(
                workspace_id, path, created_at, display_name,
                kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    row.workspace_id,
                    row.path,
                    row.created_at,
                    row.display_name,
                    row.kind,
                    row.home_scenario,
                    row.source_mode,
                    row.owner_scope,
                    row.profile_scope,
                    row.device_binding,
                    row.ui_overlay_json,
                )
                for row in normalized_rows
            ],
        )
        _bump_workspace_catalog_version(con)
        con.commit()
    try:
        ctx = get_ctx()
        emit(
            ctx.bus,
            "workspace.reset",
            {
                "workspace_ids": [row.workspace_id for row in normalized_rows],
                "catalog_version": workspace_catalog_version(),
            },
            "workspaces.index",
        )
    except Exception:
        pass


def get_workspace_overlay(workspace_id: str) -> dict[str, Any]:
    row = get_workspace(workspace_id)
    if row is None:
        return {}
    return row.ui_overlay


def get_workspace_desktop_overlay(workspace_id: str) -> dict[str, Any]:
    row = get_workspace(workspace_id)
    if row is None:
        return {}
    return row.desktop_overlay


def has_workspace_overlay(workspace_id: str) -> bool:
    row = get_workspace(workspace_id)
    return bool(row and row.has_ui_overlay)


def get_workspace_installed_overlay(workspace_id: str) -> dict[str, list[str]]:
    row = get_workspace(workspace_id)
    if row is None:
        return {"apps": [], "widgets": []}
    return row.installed_overlay


def get_workspace_pinned_widgets_overlay(workspace_id: str) -> list[dict[str, Any]]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.pinned_widgets_overlay


def get_workspace_pinned_applications_overlay(workspace_id: str) -> list[str]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.pinned_applications_overlay


def get_workspace_topbar_overlay(workspace_id: str) -> list[Any]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.topbar_overlay


def get_workspace_page_schema_overlay(workspace_id: str) -> dict[str, Any]:
    row = get_workspace(workspace_id)
    if row is None:
        return {}
    return row.page_schema_overlay


def get_workspace_icon_order_overlay(workspace_id: str) -> list[str]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.icon_order_overlay


def get_workspace_widget_order_overlay(workspace_id: str) -> list[str]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.widget_order_overlay


def get_workspace_hidden_sections_overlay(workspace_id: str) -> list[str]:
    row = get_workspace(workspace_id)
    if row is None:
        return []
    return row.hidden_sections_overlay


def get_workspace_home_scenario_ref_overlay(workspace_id: str) -> dict[str, Any]:
    row = get_workspace(workspace_id)
    if row is None:
        return {}
    return row.home_scenario_ref_overlay


def get_workspace_current_scenario_overlay(workspace_id: str) -> Optional[str]:
    row = get_workspace(workspace_id)
    if row is None or not row.has_current_scenario_overlay:
        return None
    return row.current_scenario_overlay


def set_workspace_overlay(workspace_id: str, overlay: Any) -> WebspaceManifest:
    return set_workspace_manifest(workspace_id, ui_overlay_json=overlay)


def set_workspace_desktop_overlay(workspace_id: str, desktop: Any) -> WebspaceManifest:
    def patch(overlay: dict[str, Any]) -> None:
        overlay["desktop"] = desktop

    return set_workspace_manifest(workspace_id, _patch_ui_overlay=patch)


def set_workspace_home_scenario_ref_overlay(workspace_id: str, scenario_ref: Any) -> WebspaceManifest:
    normalized = _normalize_home_scenario_ref(scenario_ref)

    def patch(overlay: dict[str, Any]) -> None:
        workspace = overlay.setdefault("workspace", {})
        if normalized:
            workspace["homeScenarioRef"] = normalized
        else:
            workspace.pop("homeScenarioRef", None)

    return set_workspace_manifest(workspace_id, _patch_ui_overlay=patch)


def set_workspace_current_scenario_overlay(
    workspace_id: str, scenario_id: Any, *, busy_timeout_ms: int | None = None,
    navigation_id: str | None = None,
) -> WebspaceManifest:
    from adaos.services.yjs.projection_convergence import navigation_commit, navigation_selector_override
    workspace_id = _normalize_workspace_id(workspace_id)
    guard = navigation_commit(workspace_id, navigation_id) if navigation_id else navigation_selector_override(workspace_id)
    with guard:
        return _set_workspace_current_scenario_overlay(workspace_id, scenario_id, busy_timeout_ms=busy_timeout_ms)


def _set_workspace_current_scenario_overlay(
    workspace_id: str,
    scenario_id: Any,
    *,
    busy_timeout_ms: int | None = None,
    home_scenario: Any = _UNSET,
    require_existing: bool = False,
    timing_sink: dict[str, float] | None = None,
    authorize: Callable[[WebspaceManifest], None] | None = None,
    expected_selection_revision: str | None = None,
    next_selection_revision: str | None = None,
) -> WebspaceManifest:
    fast_write_started = time.perf_counter() if busy_timeout_ms is not None else None
    fast_write_locked = False
    workspace_id = _normalize_workspace_id(workspace_id)
    if not require_existing:
        ensure_workspace(workspace_id)

    def observe(name: str, started: float) -> None:
        if timing_sink is not None:
            timing_sink[name] = round((time.perf_counter() - started) * 1000, 3)

    try:
        started = time.perf_counter()
        sql = get_ctx().sql
        observe("resolve_sql", started)
        started = time.perf_counter()
        with sql.connect() as con:
            observe("sqlite_connect", started)
            started = time.perf_counter()
            if busy_timeout_ms is not None:
                _bound_workspace_writer(con, busy_timeout_ms)
            observe("connection_config", started)
            started = time.perf_counter()
            # A confirmed navigation receipt addresses an already admitted
            # Workspace. It is not a schema/default initialization command.
            # The current native row and catalog singleton below must exist.
            if not require_existing:
                _ensure_schema(con)
            observe("schema", started)
            # Merge into the current row at the actual writer boundary. A
            # concurrent pin/overlay edit must not disappear behind an older
            # navigation's manifest snapshot.
            started = time.perf_counter()
            try:
                con.execute("BEGIN IMMEDIATE")
            finally:
                observe("writer_admission", started)
            started = time.perf_counter()
            selected_columns = _ROW_SELECT
            if require_existing:
                selected_columns += ", (SELECT version FROM workspace_catalog_state WHERE singleton=1)"
            row = con.execute(
                f"SELECT {selected_columns} FROM y_workspaces WHERE workspace_id=?", (workspace_id,),
            ).fetchone()
            observe("manifest_row_read", started)
            if row is None:
                raise WorkspaceDeletedError(f"workspace_deleted:{workspace_id}")
            catalog_version_before = None
            if require_existing:
                catalog_version_before = row[-1]
                if type(catalog_version_before) is not int or catalog_version_before < 0:
                    raise sqlite3.OperationalError("workspace_catalog_state_unavailable")
                row = row[:-1]
            current = _row_from_db(row)
            if expected_selection_revision is not None and current.selection_revision != expected_selection_revision:
                raise _WorkspaceSelectionChanged("workspace_selection_revision_changed")
            if authorize is not None:
                # This transaction has observed the actual existing Workspace
                # and acquired its bounded writer. Recheck policy here, not
                # before a potentially delayed writer admission.
                started = time.perf_counter()
                try:
                    authorize(current)
                finally:
                    observe("desktop_access", started)
            started = time.perf_counter()
            overlay = current.ui_overlay
            workspace = dict(overlay.get("workspace")) if isinstance(overlay.get("workspace"), dict) else {}
            normalized = _normalize_current_scenario(scenario_id)
            workspace.pop("current_scenario", None)
            if normalized:
                workspace["currentScenario"] = normalized
                overlay["workspace"] = workspace
            else:
                workspace.pop("currentScenario", None)
                if workspace:
                    overlay["workspace"] = workspace
                else:
                    overlay.pop("workspace", None)
            encoded_overlay = _encode_ui_overlay_json(overlay)
            next_home = current.home_scenario if home_scenario is _UNSET else _normalize_optional_text(home_scenario)
            revision = next_selection_revision or uuid4().hex
            observe("overlay_merge", started)
            if encoded_overlay == current.ui_overlay_json and next_home == current.home_scenario:
                con.execute("UPDATE y_workspaces SET selection_revision=? WHERE workspace_id=?", (revision, workspace_id))
                started = time.perf_counter()
                con.commit()
                observe("commit", started)
                return replace(current, selection_revision=revision)
            started = time.perf_counter()
            con.execute(
                "UPDATE y_workspaces SET ui_overlay_json=?, home_scenario=?, selection_revision=? WHERE workspace_id=?",
                (encoded_overlay, next_home, revision, workspace_id),
            )
            observe("manifest_update", started)
            started = time.perf_counter()
            catalog_version = _bump_workspace_catalog_version(con, observed_version=catalog_version_before)
            observe("catalog_version", started)
            started = time.perf_counter()
            con.commit()
            observe("commit", started)
            started = time.perf_counter()
        observe("connection_exit", started)
    except sqlite3.OperationalError as exc:
        fast_write_locked = "locked" in str(exc).lower()
        raise
    finally:
        if fast_write_started is not None:
            elapsed_ms = round((time.perf_counter() - fast_write_started) * 1000.0, 3)
            with _WORKSPACE_SCHEMA_LOCK:
                diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
                diagnostics["overlay_fast_write_total"] = int(
                    diagnostics.get("overlay_fast_write_total") or 0
                ) + 1
                if fast_write_locked:
                    diagnostics["overlay_fast_lock_total"] = int(
                        diagnostics.get("overlay_fast_lock_total") or 0
                    ) + 1
                diagnostics["overlay_fast_timeout_ms"] = max(
                    25,
                    min(1_000, int(busy_timeout_ms)),
                )
                diagnostics["last_overlay_fast_write_ms"] = elapsed_ms
                diagnostics["max_overlay_fast_write_ms"] = max(
                    float(diagnostics.get("max_overlay_fast_write_ms") or 0.0),
                    elapsed_ms,
                )

    updated = replace(current, ui_overlay_json=encoded_overlay, home_scenario=next_home, selection_revision=revision)
    started = time.perf_counter()
    _emit_workspace_event(
        "workspace.manifest.changed",
        updated,
        catalog_version=catalog_version,
    )
    observe("event_emit", started)
    return updated


def _scenario_overlay_busy_timeout_ms() -> int:
    raw = str(os.environ.get("ADAOS_SCENARIO_OVERLAY_BUSY_TIMEOUT_MS") or "").strip()
    try:
        value = int(raw) if raw else 200
    except ValueError:
        value = 200
    return max(25, min(1_000, value))


def _bound_workspace_writer(con, timeout_ms: int) -> None:
    bounded_timeout_ms = max(25, min(1_000, int(timeout_ms)))
    con.execute(f"PRAGMA busy_timeout={bounded_timeout_ms}")
    set_gate_timeout = getattr(con, "set_write_gate_timeout", None)
    if callable(set_gate_timeout):
        set_gate_timeout(bounded_timeout_ms / 1000.0)


@contextmanager
def workspace_selection_publication_cut(workspace_id: str, selection_revision: str):
    """Keep a reconstructed projection ordered with explicit Workspace writes."""
    with get_ctx().sql.connect() as con:
        _bound_workspace_writer(con, _scenario_overlay_busy_timeout_ms())
        con.execute("BEGIN IMMEDIATE")
        try:
            current = con.execute(
                "SELECT 1 FROM y_workspaces WHERE workspace_id=? AND selection_revision=?",
                (workspace_id, selection_revision),
            ).fetchone()
            yield current is not None
        finally:
            con.rollback()


def _require_deferred_selection_authority(
    receipt: NavigationSelectorReceipt, row: WebspaceManifest, *, restoring: bool,
) -> None:
    from adaos.services.applications.lifecycle import trial_launcher_blocker
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    if receipt.application_id is not None or (restoring and row.effective_source_mode == "workspace"):
        try:
            observed = addressed_scenario_release_observation(
                get_ctx(), row.workspace_id, receipt.target.scenario_id,
                workspace_is_dev=row.is_dev or row.effective_source_mode != "workspace", observe_admission=True,
            )
        except (NavigationProjectionUnavailable, RuntimeChannelConflict, TrialRuntimeUnavailable, ApplicationStoreError,
                OSError, ValueError) as exc:
            raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_authority_unavailable") from exc
        if receipt.application_id is None:
            if observed is not None:
                raise _WorkspaceSelectionChanged("workspace_selection_authority_changed")
        elif (observed is None or observed.authority.application_id != receipt.application_id
                or observed.authority.release_digest != receipt.application_release_digest
                or observed.digest != receipt.runtime_authority_digest):
            raise _WorkspaceSelectionChanged("workspace_selection_authority_changed")
        elif observed.admission_fact is None or trial_launcher_blocker(observed.admission_fact) is not None:
            raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_admission_unavailable")

    if restoring and receipt.application_id is None:
        from adaos.services.scenario.webspace_runtime import _scenario_exists_for_source_mode

        if not _scenario_exists_for_source_mode(receipt.target.scenario_id, source_mode=row.effective_source_mode,
                                                webspace_id=row.workspace_id):
            raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_scenario_unavailable")


def _write_navigation_selector(
    receipt: NavigationSelectorReceipt, *, deferred: DeferredWorkspaceSelection | None = None,
    restoring: bool = False, timing_sink: dict[str, float] | None = None,
) -> WebspaceManifest:
    target = receipt.target
    access = target.desktop_access

    def authorize(row: WebspaceManifest) -> None:
        if target.home_navigation and not target.set_home and row.effective_home_scenario != target.scenario_id:
            raise _WorkspaceSelectionChanged("workspace_home_changed")
        if access is not None:
            from adaos.services.desktop_applications import require_desktop_navigation_policy

            require_desktop_navigation_policy(
                receipt.webspace_id, access.principal, bound=access,
                application_id=receipt.application_id, release_digest=receipt.application_release_digest,
                administer=target.set_home, timing_sink=timing_sink,
            )
        if deferred is not None:
            _require_deferred_selection_authority(receipt, row, restoring=restoring)

    return _set_workspace_current_scenario_overlay(
        receipt.webspace_id, receipt.overlay_scenario_id,
        home_scenario=target.scenario_id if target.set_home else _UNSET,
        busy_timeout_ms=_scenario_overlay_busy_timeout_ms(), require_existing=True, timing_sink=timing_sink,
        expected_selection_revision=deferred.expected_revision if deferred is not None else None,
        next_selection_revision=deferred.next_revision if deferred is not None else None,
        authorize=authorize if access is not None or deferred is not None or target.home_navigation else None,
    )


def _discard_deferred_selection(selection: DeferredWorkspaceSelection) -> None:
    from adaos.services.workspaces.selection_recovery import clear_deferred_selection
    from adaos.services.yjs.projection_convergence import navigation_selector_recovery

    try:
        with navigation_selector_recovery(selection.receipt.webspace_id):
            clear_deferred_selection(selection)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # A committed row advanced the comparison cut even when the file
        # cannot yet be cleared. The old receipt cannot apply twice.
        _log.warning("Workspace selector cleanup failed webspace=%s error_type=%s",
                     selection.receipt.webspace_id, type(exc).__name__)


def recover_workspace_selection(row: WebspaceManifest) -> WebspaceManifest:
    """Settle a previously confirmed selector before the first active room opens."""
    from adaos.services.personalization_access import PersonalizationAccessError
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from adaos.services.workspaces.selection_recovery import read_deferred_selection
    from adaos.services.yjs.projection_convergence import navigation_selector_recovery

    if not runtime_shared_state_write_authorized():
        return row
    with navigation_selector_recovery(row.workspace_id) as should_recover:
        if not should_recover:
            return row
        try:
            pending = read_deferred_selection(row.workspace_id)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_receipt_invalid") from exc
        if pending is None:
            return row
        try:
            if row.selection_revision != pending.expected_revision:
                # The supplied row may predate the durable receipt. Re-observe
                # the current row before retiring a different revision.
                current = observe_workspace_manifest(row.workspace_id)
                if current is None:
                    raise WorkspaceDeletedError(f"workspace_deleted:{row.workspace_id}")
                if current.selection_revision != pending.expected_revision:
                    _discard_deferred_selection(pending)
                    return current
            applied = _write_navigation_selector(
                pending.receipt, deferred=pending, restoring=True,
            )
        except (_WorkspaceSelectionChanged, CallerAccessDenied) as exc:
            _discard_deferred_selection(pending)
            _log.info("Workspace selector recovery retired webspace=%s error_type=%s",
                      row.workspace_id, type(exc).__name__)
            current = observe_workspace_manifest(row.workspace_id)
            if current is None:
                raise WorkspaceDeletedError(f"workspace_deleted:{row.workspace_id}") from exc
            return current
        except (sqlite3.Error, OSError, PersonalizationAccessError) as exc:
            raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_recovery_pending") from exc
        _discard_deferred_selection(pending)
        _log.info("Workspace selector recovered webspace=%s request_id=%s", row.workspace_id, pending.receipt.request_id)
        return applied


def _persist_navigation_selector(
    receipt: NavigationSelectorReceipt, *, deferred: DeferredWorkspaceSelection | None = None,
) -> None:
    from adaos.services.yjs.projection_convergence import (
        mark_navigation_selector_persistence, navigation_selector_write,
    )

    started = time.perf_counter()
    phases: dict[str, float] = {}
    failed = True
    try:
        fence_started = time.perf_counter()
        with navigation_selector_write(receipt):
            phases["navigation_fence"] = round((time.perf_counter() - fence_started) * 1000, 3)
            _write_navigation_selector(receipt, deferred=deferred, timing_sink=phases)
            if deferred is not None:
                _discard_deferred_selection(deferred)
            receipt_started = time.perf_counter()
            mark_navigation_selector_persistence(receipt, "ready")
            phases["receipt_mark"] = round((time.perf_counter() - receipt_started) * 1000, 3)
        failed = False
    finally:
        elapsed = (time.perf_counter() - started) * 1000
        log = _log.info if failed or elapsed >= 100 else _log.debug
        log("workspace navigation selector observation webspace=%s request_id=%s total_ms=%.3f failed=%s phases_ms=%s",
            receipt.webspace_id, receipt.request_id, elapsed, failed, phases)


def apply_navigation_selector_receipt(
    receipt: NavigationSelectorReceipt, *, unchanged_revision: str | None = None,
) -> dict[str, Any]:
    """Persist one confirmed owner selection, or enqueue its exact retry."""
    from adaos.services.yjs.projection_convergence import (
        NavigationSuperseded, mark_navigation_selector_persistence,
        navigation_selector_persistence, navigation_selector_write,
    )
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.personalization_access import PersonalizationAccessError
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from adaos.services.workspaces.selection_recovery import read_deferred_selection, stage_deferred_selection

    try:
        with navigation_selector_write(receipt):
            observation = navigation_selector_persistence(receipt.webspace_id, receipt.request_id)
            if observation is not None and observation["state"] != "awaiting_write":
                return observation
            try:
                previous = read_deferred_selection(receipt.webspace_id) if unchanged_revision is not None else None
                if unchanged_revision is not None and (previous is None or previous.expected_revision != unchanged_revision):
                    # Preserve the no-op when no deferred write can apply to
                    # the observed Workspace selection.
                    mark_navigation_selector_persistence(receipt, "ready")
                else:
                    _persist_navigation_selector(receipt)
                    if previous is not None:
                        _discard_deferred_selection(previous)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                row = observe_workspace_manifest(receipt.webspace_id)
                if row is None:
                    raise WorkspaceDeletedError(f"workspace_deleted:{receipt.webspace_id}") from exc
                if not runtime_shared_state_write_authorized() or row.selection_revision is None:
                    raise WorkspaceSelectionRecoveryUnavailable("workspace_selection_receipt_unavailable") from exc
                if (receipt.target.home_navigation and not receipt.target.set_home
                        and row.effective_home_scenario != receipt.target.scenario_id):
                    raise _WorkspaceSelectionChanged("workspace_home_changed") from exc
                stage_started = time.perf_counter()
                pending = stage_deferred_selection(receipt, row.selection_revision)
                _log.info("Workspace selector deferred durably webspace=%s request_id=%s elapsed_ms=%.3f",
                          receipt.webspace_id, receipt.request_id, (time.perf_counter() - stage_started) * 1000)
                mark_navigation_selector_persistence(
                    receipt, "deferred", reason="sqlite_locked", expected_selection_revision=pending.expected_revision,
                )
                _enqueue_current_scenario_overlay(
                    receipt.webspace_id,
                    _PendingScenarioOverlay(
                        receipt.overlay_scenario_id, time.time(), "scenario_switch.sqlite_locked",
                        deferred_selection=pending,
                    ),
                )
    except NavigationSuperseded:
        raise
    except _WorkspaceSelectionChanged:
        mark_navigation_selector_persistence(receipt, "failed", reason="workspace_selection_changed")
    except (CallerAccessDenied, PersonalizationAccessError) as exc:
        mark_navigation_selector_persistence(receipt, "failed", reason=(
            "desktop_access_denied" if isinstance(exc, CallerAccessDenied) else "desktop_access_unavailable"
        ))
    except Exception as exc:
        mark_navigation_selector_persistence(receipt, "failed", reason="selector_storage_error")
        _log.warning("confirmed navigation selector persistence failed webspace=%s error_type=%s",
                     receipt.webspace_id, type(exc).__name__)
    observation = navigation_selector_persistence(receipt.webspace_id, receipt.request_id)
    if observation is None:
        raise NavigationSuperseded()
    return observation


def _current_scenario_overlay_retry_worker() -> None:
    global _CURRENT_SCENARIO_OVERLAY_WORKER
    from adaos.services.yjs.projection_convergence import (
        NavigationSuperseded, mark_navigation_selector_persistence,
    )
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.personalization_access import PersonalizationAccessError

    retry_delay_s = 0.25
    while True:
        with _WORKSPACE_SCHEMA_LOCK:
            if not _PENDING_CURRENT_SCENARIO_OVERLAYS:
                _CURRENT_SCENARIO_OVERLAY_WORKER = None
                return
            webspace_id = next(iter(_PENDING_CURRENT_SCENARIO_OVERLAYS))
            pending = _PENDING_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id)
            _INFLIGHT_CURRENT_SCENARIO_OVERLAYS[webspace_id] = pending
        deferred = pending.deferred_selection
        try:
            if deferred is not None:
                _persist_navigation_selector(deferred.receipt, deferred=deferred)
            elif pending.navigation_id:
                set_workspace_current_scenario_overlay(webspace_id, pending.scenario_id, navigation_id=pending.navigation_id)
            else:
                set_workspace_current_scenario_overlay(webspace_id, pending.scenario_id)
        except NavigationSuperseded:
            with _WORKSPACE_SCHEMA_LOCK:
                _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
                _WORKSPACE_PERSISTENCE_DIAGNOSTICS["overlay_superseded_total"] += 1
            continue
        except (_WorkspaceSelectionChanged, WorkspaceDeletedError, CallerAccessDenied) as exc:
            if deferred is not None:
                _discard_deferred_selection(deferred)
                reason = "desktop_access_denied" if isinstance(exc, CallerAccessDenied) else "workspace_selection_changed"
                mark_navigation_selector_persistence(deferred.receipt, "failed", reason=reason)
            with _WORKSPACE_SCHEMA_LOCK:
                _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
                _WORKSPACE_PERSISTENCE_DIAGNOSTICS["overlay_superseded_total"] += 1
            continue
        except (sqlite3.OperationalError, WorkspaceSelectionRecoveryUnavailable) as exc:
            if isinstance(exc, sqlite3.OperationalError) and "locked" not in str(exc).lower():
                if deferred is not None:
                    mark_navigation_selector_persistence(deferred.receipt, "failed", reason="selector_storage_error")
                with _WORKSPACE_SCHEMA_LOCK:
                    _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
                    diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
                    diagnostics["overlay_failed_total"] = int(diagnostics.get("overlay_failed_total") or 0) + 1
                    diagnostics["last_overlay_error"] = f"{type(exc).__name__}: {exc}"
                _log.warning(
                    "deferred current scenario overlay failed webspace=%s scenario=%s reason=%s",
                    webspace_id,
                    pending.scenario_id,
                    pending.reason,
                    exc_info=True,
                )
                continue
            with _WORKSPACE_SCHEMA_LOCK:
                _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
                diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
                diagnostics["overlay_retry_total"] = int(diagnostics.get("overlay_retry_total") or 0) + 1
                diagnostics["last_overlay_error"] = f"{type(exc).__name__}: {exc}"
                # Keep a newer request when the desired scenario changed while this write was waiting.
                _PENDING_CURRENT_SCENARIO_OVERLAYS.setdefault(
                    webspace_id,
                    pending,
                )
            time.sleep(retry_delay_s)
            retry_delay_s = min(2.0, retry_delay_s * 2.0)
            continue
        except Exception as exc:
            if deferred is not None:
                reason = "desktop_access_unavailable" if isinstance(exc, PersonalizationAccessError) else "selector_storage_error"
                mark_navigation_selector_persistence(deferred.receipt, "failed", reason=reason)
            with _WORKSPACE_SCHEMA_LOCK:
                _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
                diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
                diagnostics["overlay_failed_total"] = int(diagnostics.get("overlay_failed_total") or 0) + 1
                diagnostics["last_overlay_error"] = f"{type(exc).__name__}: {exc}"
            _log.warning(
                "deferred current scenario overlay failed webspace=%s scenario=%s reason=%s",
                webspace_id,
                pending.scenario_id,
                pending.reason,
                exc_info=True,
            )
            continue

        retry_delay_s = 0.25
        with _WORKSPACE_SCHEMA_LOCK:
            _INFLIGHT_CURRENT_SCENARIO_OVERLAYS.pop(webspace_id, None)
            diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
            diagnostics["overlay_recovered_total"] = int(diagnostics.get("overlay_recovered_total") or 0) + 1
            diagnostics["last_overlay_recovered_at"] = time.time()
            diagnostics["last_overlay_error"] = ""


def defer_workspace_current_scenario_overlay(
    workspace_id: str,
    scenario_id: Any,
    *,
    reason: str,
    navigation_id: str | None = None,
) -> dict[str, Any]:
    from adaos.services.yjs.projection_convergence import navigation_commit
    token = _normalize_workspace_id(workspace_id)
    normalized_reason = str(reason or "sqlite.locked").strip() or "sqlite.locked"
    with navigation_commit(token, navigation_id):
        return _enqueue_current_scenario_overlay(
            token, _PendingScenarioOverlay(scenario_id, time.time(), normalized_reason, navigation_id),
        )


def _enqueue_current_scenario_overlay(token: str, pending: _PendingScenarioOverlay) -> dict[str, Any]:
    global _CURRENT_SCENARIO_OVERLAY_WORKER
    with _WORKSPACE_SCHEMA_LOCK:
        coalesced = (
            token in _PENDING_CURRENT_SCENARIO_OVERLAYS
            or token in _INFLIGHT_CURRENT_SCENARIO_OVERLAYS
        )
        _PENDING_CURRENT_SCENARIO_OVERLAYS[token] = pending
        diagnostics = _WORKSPACE_PERSISTENCE_DIAGNOSTICS
        diagnostics["overlay_deferred_total"] = int(diagnostics.get("overlay_deferred_total") or 0) + 1
        if coalesced:
            diagnostics["overlay_coalesced_total"] = int(diagnostics.get("overlay_coalesced_total") or 0) + 1
        diagnostics["last_overlay_deferred_at"] = pending.requested_at
        diagnostics["last_overlay_webspace_id"] = token
        diagnostics["last_overlay_scenario_id"] = str(pending.scenario_id or "").strip()
        diagnostics["last_overlay_reason"] = pending.reason
        if _CURRENT_SCENARIO_OVERLAY_WORKER is None or not _CURRENT_SCENARIO_OVERLAY_WORKER.is_alive():
            _CURRENT_SCENARIO_OVERLAY_WORKER = threading.Thread(
                target=_current_scenario_overlay_retry_worker,
                name="adaos-workspace-overlay-persistence",
                daemon=True,
            )
            _CURRENT_SCENARIO_OVERLAY_WORKER.start()
    return {
        "accepted": True,
        "pending": True,
        "coalesced": coalesced,
        "webspace_id": token,
        "scenario_id": str(pending.scenario_id or "").strip() or None,
        "reason": pending.reason,
        "requested_at": pending.requested_at,
    }


def _set_workspace_desktop_field(workspace_id: str, field: str, value: Any) -> WebspaceManifest:
    def patch(overlay: dict[str, Any]) -> None:
        overlay.setdefault("desktop", {})[field] = value

    return set_workspace_manifest(workspace_id, _patch_ui_overlay=patch)


def set_workspace_installed_overlay(workspace_id: str, installed: Any) -> WebspaceManifest:
    value = {
        "apps": _dedupe_text_list((installed or {}).get("apps") if isinstance(installed, dict) else []),
        "widgets": _dedupe_text_list((installed or {}).get("widgets") if isinstance(installed, dict) else []),
        "removedApps": _dedupe_text_list((installed or {}).get("removedApps") if isinstance(installed, dict) else []),
        "removedWidgets": _dedupe_text_list((installed or {}).get("removedWidgets") if isinstance(installed, dict) else []),
    }
    return _set_workspace_desktop_field(workspace_id, "installed", value)


def set_workspace_pinned_widgets_overlay(workspace_id: str, pinned_widgets: Any) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "pinnedWidgets", _normalize_overlay_widget_list(pinned_widgets))


def set_workspace_pinned_applications_overlay(
    workspace_id: str, pinned_applications: Any
) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "pinnedApplications", _clone_overlay_text_list(pinned_applications))


def set_workspace_topbar_overlay(workspace_id: str, topbar: Any) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "topbar", _clone_overlay_json_list(topbar))


def set_workspace_page_schema_overlay(workspace_id: str, page_schema: Any) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "pageSchema", _clone_overlay_json_dict(page_schema))


def set_workspace_icon_order_overlay(workspace_id: str, icon_order: Any, *, visible: frozenset[str] | None = None) -> WebspaceManifest:
    requested = _clone_overlay_text_list(icon_order)
    if visible is None:
        return _set_workspace_desktop_field(workspace_id, "iconOrder", requested)
    if set(requested) - visible:
        raise ValueError("An icon order must address visible launchers")

    def patch(overlay: dict[str, Any]) -> None:
        desktop = overlay.setdefault("desktop", {})
        next_visible = iter(requested)
        order = []
        for reference in desktop.get("iconOrder", ()):
            if reference not in visible:
                order.append(reference)
            else:
                replacement = next(next_visible, None)
                if replacement is not None:
                    order.append(replacement)
        desktop["iconOrder"] = [*order, *next_visible]

    return set_workspace_manifest(workspace_id, _patch_ui_overlay=patch)


def set_workspace_icon_media_item(workspace_id: str, item_id: str, media: Mapping[str, Any] | None) -> WebspaceManifest:
    def patch(overlay: dict[str, Any]) -> None:
        desktop = overlay.setdefault("desktop", {})
        overrides = desktop.setdefault("iconMediaOverrides", {})
        if media is None:
            overrides.pop(item_id, None)
        else:
            overrides[item_id] = dict(media)

    return set_workspace_manifest(workspace_id, _patch_ui_overlay=patch)


def set_workspace_widget_order_overlay(workspace_id: str, widget_order: Any) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "widgetOrder", _clone_overlay_text_list(widget_order))


def set_workspace_hidden_sections_overlay(workspace_id: str, hidden_sections: Any) -> WebspaceManifest:
    return _set_workspace_desktop_field(workspace_id, "hiddenSections", _clone_overlay_text_list(hidden_sections))
