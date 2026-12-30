from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Dict, List, Optional

from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.yjs.doc import async_get_ydoc, async_read_ydoc, get_ydoc, mutate_live_room
from adaos.services.yjs.scenario_projection import effective_branch, set_effective_branch
from adaos.services.yjs.store import ystore_write_metadata, ystore_write_metadata_sync
from adaos.services.yjs.webspace import default_webspace_id
from adaos.services.workspaces import index as workspace_index

_log = logging.getLogger("adaos.io_web.desktop")


# Browser install actions are read-modify-write operations over a shared
# desktop document.  Serialize them per webspace so concurrent requests cannot
# both read the same snapshot and let the last full-list write erase the first
# action.  The API also supplies the desired state (rather than relying on a
# non-idempotent toggle), which makes retries safe.
_desktop_install_locks: dict[str, asyncio.Lock] = {}


def _desktop_install_lock(webspace_id: str) -> asyncio.Lock:
    lock = _desktop_install_locks.get(webspace_id)
    if lock is None:
        lock = asyncio.Lock()
        _desktop_install_locks[webspace_id] = lock
    return lock


def _desktop_async_write_meta():
    return ystore_write_metadata(
        root_names=["data", "ui"],
        source="io_web.desktop",
        owner="core:desktop",
        channel="core.desktop.async",
    )


def _desktop_sync_write_meta():
    return ystore_write_metadata_sync(
        root_names=["data", "ui"],
        source="io_web.desktop",
        owner="core:desktop",
        channel="core.desktop.sync",
    )


def _clone_json_like(value: Any) -> Any:
    to_json = getattr(value, "to_json", None)
    if callable(to_json):
        try:
            raw = to_json()
            if isinstance(raw, str):
                return json.loads(raw)
            return json.loads(json.dumps(raw, ensure_ascii=True))
        except Exception:
            pass
    try:
        return json.loads(json.dumps(value, ensure_ascii=True))
    except Exception:
        if value is None:
            return None
        if isinstance(value, (str, bytes, bytearray)):
            return value
        if isinstance(value, Mapping):
            return {str(k): _clone_json_like(v) for k, v in value.items()}
        items = getattr(value, "items", None)
        if callable(items):
            try:
                return {str(k): _clone_json_like(v) for k, v in items() if str(k)}
            except Exception:
                return {}
        if isinstance(value, Iterable):
            try:
                return [_clone_json_like(v) for v in value]
            except Exception:
                return []
        return str(value)


def _coerce_dict(value: Any) -> Dict[str, Any]:
    """
    Best-effort conversion of YJS map-like values to a plain dict.

    y_py map objects are not guaranteed to implement `collections.abc.Mapping`
    but typically expose `.items()`. Treating them as non-mapping silently
    drops state (e.g. installed apps/widgets) during scenario switches.
    """
    payload = _clone_json_like(value)
    return dict(payload) if isinstance(payload, dict) else {}


def _iter_ids(value: Any) -> List[str]:
    """
    Extract string ids from list-like values (including YArray-like iterables).
    """
    payload = _clone_json_like(value)
    if payload is None:
        return []
    if isinstance(payload, (str, bytes, bytearray)) or isinstance(payload, Mapping):
        return []
    if not isinstance(payload, Iterable):
        return []
    out: List[str] = []
    for item in payload:
        if isinstance(item, (str, int)):
            out.append(str(item))
    return out


@dataclass(slots=True)
class WebDesktopInstalled:
    apps: List[str]
    widgets: List[str]
    removed_apps: List[str] = field(default_factory=list)
    removed_widgets: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, List[str]]:
        return {
            "apps": list(self.apps),
            "widgets": list(self.widgets),
            "removedApps": list(self.removed_apps),
            "removedWidgets": list(self.removed_widgets),
        }


@dataclass(slots=True)
class WebDesktopSnapshot:
    installed: WebDesktopInstalled
    pinned_widgets: List[Dict[str, Any]]
    topbar: List[Any]
    page_schema: Dict[str, Any]
    pinned_applications: List[str] = field(default_factory=list)
    icon_order: List[str] = field(default_factory=list)
    widget_order: List[str] = field(default_factory=list)
    hidden_sections: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "installed": self.installed.to_dict(),
            "pinnedWidgets": _clone_pinned_widgets(self.pinned_widgets),
            "pinnedApplications": _clone_text_list(self.pinned_applications),
            "topbar": _clone_json_list(self.topbar),
            "pageSchema": _clone_json_dict(self.page_schema),
            "iconOrder": _clone_text_list(self.icon_order),
            "widgetOrder": _clone_text_list(self.widget_order),
            "hiddenSections": _clone_text_list(self.hidden_sections),
        }


@dataclass(frozen=True, slots=True)
class DesktopApplicationPinEdit:
    workspace: workspace_index.WebspaceManifest
    snapshot: WebDesktopSnapshot
    application_aliases: dict[str, tuple[str, ...]]
    selected: list[str]
    update_icon_order: bool


def _clone_pinned_widgets(items: Any) -> List[Dict[str, Any]]:
    payload = _clone_json_like(items)
    if not isinstance(payload, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        payload = dict(item)
        payload["id"] = item_id
        item_type = payload.get("type")
        if item_type is not None:
            payload["type"] = str(item_type)
        out.append(payload)
    return out


def _clone_json_dict(value: Any) -> Dict[str, Any]:
    payload = _clone_json_like(value)
    return payload if isinstance(payload, dict) else {}


def _clone_json_list(value: Any) -> List[Any]:
    payload = _clone_json_like(value)
    return payload if isinstance(payload, list) else []


def _clone_text_list(value: Any) -> List[str]:
    payload = _clone_json_like(value)
    if not isinstance(payload, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in payload:
        token = str(item or "").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def _catalog_widgets_by_id(catalog_raw: Any) -> Dict[str, Dict[str, Any]]:
    catalog = _coerce_dict(catalog_raw)
    widgets = catalog.get("widgets")
    if not isinstance(widgets, list):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for item in widgets:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if item_id and item_id not in result:
            result[item_id] = _clone_json_dict(item)
    return result


def _refresh_pinned_widgets_from_catalog(
    pinned_widgets: List[Dict[str, Any]],
    catalog_by_id: Mapping[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not pinned_widgets or not catalog_by_id:
        return _clone_pinned_widgets(pinned_widgets)
    refreshed: List[Dict[str, Any]] = []
    for item in _clone_pinned_widgets(pinned_widgets):
        item_id = str(item.get("id") or "").strip()
        base = catalog_by_id.get(item_id)
        if not isinstance(base, dict):
            refreshed.append(item)
            continue
        merged = dict(item)
        # Pinned widgets are user layout state. Runtime fields come from the
        # live catalog so old pins cannot keep stale node routing or Y paths.
        for key in (
            "type",
            "title",
            "source",
            "visibleIf",
            "icon",
            "origin",
            "node_id",
            "node_label",
            "node_compact_label",
            "node_index",
            "node_color",
            "node_local_id",
            "remote_id",
            "groupLabel",
            "dataSource",
            "inputs",
            "actions",
            "dev",
        ):
            if key in base:
                try:
                    merged[key] = json.loads(json.dumps(base[key], ensure_ascii=True))
                except Exception:
                    merged[key] = base[key]
        refreshed.append(merged)
    return refreshed


class WebDesktopService:
    """
    High-level helper for manipulating desktop state in a webspace.

    This service hides direct YDoc operations behind a stable API that can
    be used both by SDK helpers and by skill handlers. Callers should pass
    logical identifiers (webspace_id, app/widget ids) without touching Yjs.
    """

    def __init__(self, ctx: Optional[AgentContext] = None) -> None:
        self.ctx: AgentContext = ctx or get_ctx()

    def _resolve_webspace(self, webspace_id: Optional[str]) -> str:
        token = (webspace_id or "").strip()
        return token or default_webspace_id()

    @staticmethod
    def _next_installed_state(
        installed: WebDesktopInstalled,
        item_type: str,
        target_id: str,
    ) -> WebDesktopInstalled:
        apps = set(installed.apps)
        widgets = set(installed.widgets)
        removed_apps = set(installed.removed_apps)
        removed_widgets = set(installed.removed_widgets)
        if item_type == "app":
            if target_id in apps:
                apps.remove(target_id)
                removed_apps.add(target_id)
            else:
                apps.add(target_id)
                removed_apps.discard(target_id)
        else:
            if target_id in widgets:
                widgets.remove(target_id)
                removed_widgets.add(target_id)
            else:
                widgets.add(target_id)
                removed_widgets.discard(target_id)
        return WebDesktopInstalled(
            apps=sorted(apps),
            widgets=sorted(widgets),
            removed_apps=sorted(removed_apps),
            removed_widgets=sorted(removed_widgets),
        )

    @staticmethod
    def _apply_installed_state(ydoc: Any, txn: Any, installed: WebDesktopInstalled) -> None:
        next_installed = {
            "apps": list(dict.fromkeys(installed.apps)),
            "widgets": list(dict.fromkeys(installed.widgets)),
        }
        set_effective_branch(ydoc, txn, "data", "installed", next_installed)
        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_installed_raw = desktop_next.get("installed") or {}
        desktop_installed = _coerce_dict(desktop_installed_raw)
        desktop_installed["apps"] = next_installed["apps"]
        desktop_installed["widgets"] = next_installed["widgets"]
        desktop_next["installed"] = desktop_installed
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _read_overlay_installed(webspace_id: str) -> tuple[WebDesktopInstalled, bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_installed_overlay", False):
            return WebDesktopInstalled(apps=[], widgets=[]), False
        installed = getattr(row, "installed_overlay", {}) or {}
        return (
            WebDesktopInstalled(
                apps=_iter_ids(installed.get("apps")),
                widgets=_iter_ids(installed.get("widgets")),
                removed_apps=_iter_ids(installed.get("removedApps")),
                removed_widgets=_iter_ids(installed.get("removedWidgets")),
            ),
            True,
        )

    @staticmethod
    def _persist_overlay_installed(webspace_id: str, installed: WebDesktopInstalled) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id)
        workspace_index.set_workspace_installed_overlay(webspace_id, installed.to_dict())

    @staticmethod
    def _read_overlay_pinned_widgets(webspace_id: str) -> tuple[List[Dict[str, Any]], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_pinned_widgets_overlay", False):
            return [], False
        return _clone_pinned_widgets(getattr(row, "pinned_widgets_overlay", []) or []), True

    @staticmethod
    def _persist_overlay_pinned_widgets(webspace_id: str, items: List[Dict[str, Any]]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id, "desktop.widgets.pin")
        workspace_index.set_workspace_pinned_widgets_overlay(webspace_id, _clone_pinned_widgets(items))

    @staticmethod
    def _read_overlay_pinned_applications(webspace_id: str) -> tuple[List[str], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_pinned_applications_overlay", False):
            return [], False
        return _clone_text_list(
            getattr(row, "pinned_applications_overlay", []) or []
        ), True

    @staticmethod
    def _persist_overlay_pinned_applications(
        webspace_id: str, items: List[str]
    ) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id, "desktop.applications.pin")
        from adaos.services.desktop_applications import authorize_application_pin_refs
        authorize_application_pin_refs(webspace_id, items)
        workspace_index.set_workspace_pinned_applications_overlay(
            webspace_id, _clone_text_list(items)
        )

    @staticmethod
    def _read_overlay_topbar(webspace_id: str) -> tuple[List[Any], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_topbar_overlay", False):
            return [], False
        return _clone_json_list(getattr(row, "topbar_overlay", []) or []), True

    @staticmethod
    def _persist_overlay_topbar(webspace_id: str, topbar: List[Any]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id)
        workspace_index.set_workspace_topbar_overlay(webspace_id, _clone_json_list(topbar))

    @staticmethod
    def _read_overlay_page_schema(webspace_id: str) -> tuple[Dict[str, Any], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_page_schema_overlay", False):
            return {}, False
        return _clone_json_dict(getattr(row, "page_schema_overlay", {}) or {}), True

    @staticmethod
    def _persist_overlay_page_schema(webspace_id: str, page_schema: Dict[str, Any]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id)
        workspace_index.set_workspace_page_schema_overlay(webspace_id, _clone_json_dict(page_schema))

    @staticmethod
    def _read_overlay_icon_order(webspace_id: str) -> tuple[List[str], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_icon_order_overlay", False):
            return [], False
        return _clone_text_list(getattr(row, "icon_order_overlay", []) or []), True

    @staticmethod
    def _persist_overlay_icon_order(webspace_id: str, icon_order: List[str]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id, "desktop.layout.reorder")
        workspace_index.set_workspace_icon_order_overlay(webspace_id, _clone_text_list(icon_order))

    @staticmethod
    def _read_overlay_widget_order(webspace_id: str) -> tuple[List[str], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_widget_order_overlay", False):
            return [], False
        return _clone_text_list(getattr(row, "widget_order_overlay", []) or []), True

    @staticmethod
    def _persist_overlay_widget_order(webspace_id: str, widget_order: List[str]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id, "desktop.layout.reorder")
        workspace_index.set_workspace_widget_order_overlay(webspace_id, _clone_text_list(widget_order))

    @staticmethod
    def _read_overlay_hidden_sections(webspace_id: str) -> tuple[List[str], bool]:
        row = workspace_index.get_workspace(webspace_id)
        if row is None or not getattr(row, "has_hidden_sections_overlay", False):
            return [], False
        return _clone_text_list(getattr(row, "hidden_sections_overlay", []) or []), True

    @staticmethod
    def _persist_overlay_hidden_sections(webspace_id: str, hidden_sections: List[str]) -> None:
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace_id, "desktop.layout.customize")
        workspace_index.set_workspace_hidden_sections_overlay(webspace_id, _clone_text_list(hidden_sections))

    @staticmethod
    def _apply_pinned_widgets_state(ydoc: Any, txn: Any, pinned_widgets: List[Dict[str, Any]]) -> None:
        next_pinned = _refresh_pinned_widgets_from_catalog(
            _clone_pinned_widgets(pinned_widgets),
            _catalog_widgets_by_id(effective_branch(ydoc, "data", "catalog")),
        )
        application_raw = effective_branch(ydoc, "ui", "application") or {}
        application_next = _coerce_dict(application_raw)
        app_desktop_raw = application_next.get("desktop") or {}
        app_desktop = _coerce_dict(app_desktop_raw)
        app_desktop["pinnedWidgets"] = next_pinned
        application_next["desktop"] = app_desktop
        set_effective_branch(ydoc, txn, "ui", "application", application_next)

        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["pinnedWidgets"] = next_pinned
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_pinned_applications_state(
        ydoc: Any, txn: Any, pinned_applications: List[str]
    ) -> None:
        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["pinnedApplications"] = _clone_text_list(pinned_applications)
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_topbar_state(ydoc: Any, txn: Any, topbar: List[Any]) -> None:
        next_topbar = _clone_json_list(topbar)
        application_raw = effective_branch(ydoc, "ui", "application") or {}
        application_next = _coerce_dict(application_raw)
        app_desktop_raw = application_next.get("desktop") or {}
        app_desktop = _coerce_dict(app_desktop_raw)
        app_desktop["topbar"] = next_topbar
        application_next["desktop"] = app_desktop
        set_effective_branch(ydoc, txn, "ui", "application", application_next)

        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["topbar"] = next_topbar
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_page_schema_state(ydoc: Any, txn: Any, page_schema: Dict[str, Any]) -> None:
        next_schema = _clone_json_dict(page_schema)
        application_raw = effective_branch(ydoc, "ui", "application") or {}
        application_next = _coerce_dict(application_raw)
        app_desktop_raw = application_next.get("desktop") or {}
        app_desktop = _coerce_dict(app_desktop_raw)
        app_desktop["pageSchema"] = next_schema
        application_next["desktop"] = app_desktop
        set_effective_branch(ydoc, txn, "ui", "application", application_next)

        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["pageSchema"] = next_schema
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_icon_order_state(ydoc: Any, txn: Any, icon_order: List[str]) -> None:
        next_order = _clone_text_list(icon_order)
        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next.pop("iconOrderPositions", None)
        desktop_next["iconOrder"] = next_order
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_widget_order_state(ydoc: Any, txn: Any, widget_order: List[str]) -> None:
        next_order = _clone_text_list(widget_order)
        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["widgetOrder"] = next_order
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_hidden_sections_state(ydoc: Any, txn: Any, hidden_sections: List[str]) -> None:
        next_hidden_sections = _clone_text_list(hidden_sections)
        desktop_raw = effective_branch(ydoc, "data", "desktop") or {}
        desktop_next = _coerce_dict(desktop_raw)
        desktop_next["hiddenSections"] = next_hidden_sections
        set_effective_branch(ydoc, txn, "data", "desktop", desktop_next)

    @staticmethod
    def _apply_snapshot_state(ydoc: Any, txn: Any, snapshot: WebDesktopSnapshot) -> None:
        WebDesktopService._apply_installed_state(ydoc, txn, snapshot.installed)
        WebDesktopService._apply_pinned_widgets_state(ydoc, txn, snapshot.pinned_widgets)
        WebDesktopService._apply_pinned_applications_state(
            ydoc, txn, snapshot.pinned_applications
        )
        WebDesktopService._apply_topbar_state(ydoc, txn, snapshot.topbar)
        WebDesktopService._apply_page_schema_state(ydoc, txn, snapshot.page_schema)
        WebDesktopService._apply_icon_order_state(ydoc, txn, snapshot.icon_order)
        WebDesktopService._apply_widget_order_state(ydoc, txn, snapshot.widget_order)
        WebDesktopService._apply_hidden_sections_state(ydoc, txn, snapshot.hidden_sections)

    @staticmethod
    def _read_materialized_snapshot_from_doc(
        ydoc: Any,
        *,
        installed: WebDesktopInstalled,
        installed_explicit: bool,
        pinned_widgets: List[Dict[str, Any]],
        pinned_applications: List[str],
        pinned_applications_explicit: bool,
        topbar: List[Any],
        page_schema: Dict[str, Any],
        icon_order: List[str],
        icon_order_explicit: bool,
        widget_order: List[str],
        hidden_sections: List[str],
    ) -> WebDesktopSnapshot:

        installed_raw = _coerce_dict(effective_branch(ydoc, "data", "installed") or {})
        if installed_explicit:
            # Workspace installation overlays are the durable authority.  A
            # live YDoc can temporarily lag after package activation or a
            # scenario rebuild; reading that stale materialization must not
            # hide an acknowledged Application installation from Home.
            installed_next = WebDesktopInstalled(
                apps=list(installed.apps),
                widgets=list(installed.widgets),
                removed_apps=list(installed.removed_apps),
                removed_widgets=list(installed.removed_widgets),
            )
        else:
            installed_next = WebDesktopInstalled(
                apps=_iter_ids(installed_raw.get("apps")) or list(installed.apps),
                widgets=_iter_ids(installed_raw.get("widgets")) or list(installed.widgets),
                removed_apps=list(installed.removed_apps),
                removed_widgets=list(installed.removed_widgets),
            )

        desktop_raw = _coerce_dict(effective_branch(ydoc, "data", "desktop") or {})
        pinned_next = _clone_pinned_widgets(desktop_raw.get("pinnedWidgets"))
        if not pinned_next:
            pinned_next = _clone_pinned_widgets(pinned_widgets)
        pinned_next = _refresh_pinned_widgets_from_catalog(
            pinned_next,
            _catalog_widgets_by_id(effective_branch(ydoc, "data", "catalog")),
        )
        if pinned_applications_explicit:
            # Workspace overlays are the durable authority.  A freshly
            # activated core slot can initially expose an older persisted Yjs
            # materialization; it must not roll back an acknowledged pin.
            pinned_applications_next = _clone_text_list(pinned_applications)
        elif "pinnedApplications" in desktop_raw:
            pinned_applications_next = _clone_text_list(
                desktop_raw.get("pinnedApplications")
            )
        else:
            pinned_applications_next = _clone_text_list(installed_next.apps)

        application_raw = _coerce_dict(effective_branch(ydoc, "ui", "application") or {})
        app_desktop = _coerce_dict(application_raw.get("desktop") or {})
        topbar_next = _clone_json_list(app_desktop.get("topbar"))
        if not topbar_next:
            topbar_next = _clone_json_list(desktop_raw.get("topbar"))
        if not topbar_next:
            topbar_next = _clone_json_list(topbar)

        page_schema_next = _clone_json_dict(app_desktop.get("pageSchema"))
        if not page_schema_next:
            page_schema_next = _clone_json_dict(desktop_raw.get("pageSchema"))
        if not page_schema_next:
            page_schema_next = _clone_json_dict(page_schema)

        if icon_order_explicit:
            icon_order_next = _clone_text_list(icon_order)
        else:
            icon_order_next = _clone_text_list(desktop_raw.get("iconOrder"))
            if not icon_order_next:
                icon_order_next = _clone_text_list(icon_order)

        widget_order_next = _clone_text_list(desktop_raw.get("widgetOrder"))
        if not widget_order_next:
            widget_order_next = _clone_text_list(widget_order)

        hidden_sections_next = _clone_text_list(desktop_raw.get("hiddenSections"))
        if not hidden_sections_next:
            hidden_sections_next = _clone_text_list(hidden_sections)

        return WebDesktopSnapshot(
            installed=installed_next,
            pinned_widgets=pinned_next,
            pinned_applications=pinned_applications_next,
            topbar=topbar_next,
            page_schema=page_schema_next,
            icon_order=icon_order_next,
            widget_order=widget_order_next,
            hidden_sections=hidden_sections_next,
        )

    def get_installed(self, webspace_id: Optional[str] = None) -> WebDesktopInstalled:
        """
        Read the current set of installed apps/widgets for a webspace.

        This is a read-only helper; callers that need to change the
        installed set should use ``toggle_*`` or ``set_installed*``.
        """
        webspace = self._resolve_webspace(webspace_id)
        overlay_installed, has_overlay = self._read_overlay_installed(webspace)
        if not has_overlay:
            return WebDesktopInstalled(apps=[], widgets=[])
        return overlay_installed

    async def get_installed_async(self, webspace_id: Optional[str] = None) -> WebDesktopInstalled:
        """
        Async variant of ``get_installed`` for use from async runtimes.
        """
        webspace = self._resolve_webspace(webspace_id)
        overlay_installed, has_overlay = self._read_overlay_installed(webspace)
        if not has_overlay:
            return WebDesktopInstalled(apps=[], widgets=[])
        return overlay_installed

    def observe_application_home(self, webspace_id: str) -> WebDesktopSnapshot:
        """Read the Home Application fields from one durable Workspace row."""
        row = workspace_index.observe_workspace_manifest(self._resolve_webspace(webspace_id))
        overlay = row.desktop_overlay if row else {}
        installed = overlay.get("installed", {})
        return WebDesktopSnapshot(
            installed=WebDesktopInstalled(
                apps=_iter_ids(installed.get("apps")), widgets=_iter_ids(installed.get("widgets")),
                removed_apps=_iter_ids(installed.get("removedApps")),
                removed_widgets=_iter_ids(installed.get("removedWidgets")),
            ),
            pinned_applications=workspace_index.effective_application_pins(overlay),
            pinned_widgets=[], topbar=[], page_schema={},
        )

    def get_pinned_widgets(self, webspace_id: Optional[str] = None) -> List[Dict[str, Any]]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_pinned_widgets(webspace)
        if not has_overlay:
            return []
        return items

    async def get_pinned_widgets_async(self, webspace_id: Optional[str] = None) -> List[Dict[str, Any]]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_pinned_widgets(webspace)
        if not has_overlay:
            return []
        return items

    def get_pinned_applications(
        self, webspace_id: Optional[str] = None
    ) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_pinned_applications(webspace)
        if has_overlay:
            return items
        return list(self.get_installed(webspace).apps)

    async def get_pinned_applications_async(
        self, webspace_id: Optional[str] = None
    ) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_pinned_applications(webspace)
        if has_overlay:
            return items
        return list((await self.get_installed_async(webspace)).apps)

    def get_topbar(self, webspace_id: Optional[str] = None) -> List[Any]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_topbar(webspace)
        if not has_overlay:
            return []
        return items

    async def get_topbar_async(self, webspace_id: Optional[str] = None) -> List[Any]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_topbar(webspace)
        if not has_overlay:
            return []
        return items

    def get_page_schema(self, webspace_id: Optional[str] = None) -> Dict[str, Any]:
        webspace = self._resolve_webspace(webspace_id)
        page_schema, has_overlay = self._read_overlay_page_schema(webspace)
        if not has_overlay:
            return {}
        return page_schema

    async def get_page_schema_async(self, webspace_id: Optional[str] = None) -> Dict[str, Any]:
        webspace = self._resolve_webspace(webspace_id)
        page_schema, has_overlay = self._read_overlay_page_schema(webspace)
        if not has_overlay:
            return {}
        return page_schema

    def get_icon_order(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_icon_order(webspace)
        if not has_overlay:
            return []
        return items

    async def get_icon_order_async(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_icon_order(webspace)
        if not has_overlay:
            return []
        return items

    def get_widget_order(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_widget_order(webspace)
        if not has_overlay:
            return []
        return items

    async def get_widget_order_async(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_widget_order(webspace)
        if not has_overlay:
            return []
        return items

    def get_hidden_sections(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_hidden_sections(webspace)
        if not has_overlay:
            return []
        return items

    def get_icon_media(self, webspace_id: Optional[str] = None) -> Dict[str, Any]:
        webspace = self._resolve_webspace(webspace_id)
        return _clone_json_dict(workspace_index.get_workspace_desktop_overlay(webspace).get("iconMediaOverrides"))

    async def set_icon_media(self, item_id: str, media: Optional[Dict[str, Any]], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        from adaos.services.applications.presentation import is_desktop_icon_media
        from adaos.services.desktop_access import authorize_desktop_change
        authorize_desktop_change(webspace, "desktop.layout.customize")
        if workspace_index.get_workspace(webspace) is None:
            raise ValueError("Desktop Webspace does not exist")
        if not item_id or len(item_id) > 240 or item_id in {"__proto__", "constructor", "prototype"}:
            raise ValueError("A bounded exact catalog item id is required")
        if media is not None and not is_desktop_icon_media(media):
            raise ValueError("A digest-bound local raster media descriptor is required")
        workspace_index.set_workspace_icon_media_item(webspace, item_id, media)

        def apply(doc: Any, txn: Any) -> None:
            desktop = _coerce_dict(effective_branch(doc, "data", "desktop") or {})
            desktop["iconMediaOverrides"] = self.get_icon_media(webspace)
            set_effective_branch(doc, txn, "data", "desktop", desktop)

        if mutate_live_room(webspace, apply, root_names=["data", "ui"], source="io_web.desktop",
                            owner="core:desktop", channel="core.desktop.live_room"):
            return
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as doc:
                with doc.begin_transaction() as txn:
                    apply(doc, txn)

    async def get_hidden_sections_async(self, webspace_id: Optional[str] = None) -> List[str]:
        webspace = self._resolve_webspace(webspace_id)
        items, has_overlay = self._read_overlay_hidden_sections(webspace)
        if not has_overlay:
            return []
        return items

    def get_snapshot(self, webspace_id: Optional[str] = None) -> WebDesktopSnapshot:
        webspace = self._resolve_webspace(webspace_id)
        installed, installed_explicit = self._read_overlay_installed(webspace)
        pinned_widgets = self.get_pinned_widgets(webspace)
        pinned_applications, pinned_applications_explicit = (
            self._read_overlay_pinned_applications(webspace)
        )
        if not pinned_applications_explicit:
            pinned_applications = list(installed.apps)
        topbar = self.get_topbar(webspace)
        page_schema = self.get_page_schema(webspace)
        icon_order, icon_order_explicit = self._read_overlay_icon_order(webspace)
        widget_order = self.get_widget_order(webspace)
        hidden_sections = self.get_hidden_sections(webspace)
        try:
            with get_ydoc(webspace) as ydoc:
                return self._read_materialized_snapshot_from_doc(
                    ydoc,
                    installed=installed,
                    installed_explicit=installed_explicit,
                    pinned_widgets=pinned_widgets,
                    pinned_applications=pinned_applications,
                    pinned_applications_explicit=pinned_applications_explicit,
                    topbar=topbar,
                    page_schema=page_schema,
                    icon_order=icon_order,
                    icon_order_explicit=icon_order_explicit,
                    widget_order=widget_order,
                    hidden_sections=hidden_sections,
                )
        except Exception:
            return WebDesktopSnapshot(
                installed=installed,
                pinned_widgets=pinned_widgets,
                pinned_applications=pinned_applications,
                topbar=topbar,
                page_schema=page_schema,
                icon_order=icon_order,
                widget_order=widget_order,
                hidden_sections=hidden_sections,
            )

    async def get_snapshot_async(self, webspace_id: Optional[str] = None) -> WebDesktopSnapshot:
        webspace = self._resolve_webspace(webspace_id)
        installed, installed_explicit = self._read_overlay_installed(webspace)
        pinned_widgets = await self.get_pinned_widgets_async(webspace)
        pinned_applications, pinned_applications_explicit = (
            self._read_overlay_pinned_applications(webspace)
        )
        if not pinned_applications_explicit:
            pinned_applications = list(installed.apps)
        topbar = await self.get_topbar_async(webspace)
        page_schema = await self.get_page_schema_async(webspace)
        icon_order, icon_order_explicit = self._read_overlay_icon_order(webspace)
        widget_order = await self.get_widget_order_async(webspace)
        hidden_sections = await self.get_hidden_sections_async(webspace)
        try:
            async with async_read_ydoc(webspace) as ydoc:
                return self._read_materialized_snapshot_from_doc(
                    ydoc,
                    installed=installed,
                    installed_explicit=installed_explicit,
                    pinned_widgets=pinned_widgets,
                    pinned_applications=pinned_applications,
                    pinned_applications_explicit=pinned_applications_explicit,
                    topbar=topbar,
                    page_schema=page_schema,
                    icon_order=icon_order,
                    icon_order_explicit=icon_order_explicit,
                    widget_order=widget_order,
                    hidden_sections=hidden_sections,
                )
        except Exception:
            return WebDesktopSnapshot(
                installed=installed,
                pinned_widgets=pinned_widgets,
                pinned_applications=pinned_applications,
                topbar=topbar,
                page_schema=page_schema,
                icon_order=icon_order,
                widget_order=widget_order,
                hidden_sections=hidden_sections,
            )

    def set_installed(self, installed: WebDesktopInstalled, webspace_id: Optional[str] = None) -> None:
        """
        Replace the installed apps/widgets set for a webspace.

        This is primarily intended for restoring state after a YJS
        reload; typical UI interactions should continue to use
        ``toggle_install``.
        """
        webspace = self._resolve_webspace(webspace_id)
        apps = list(dict.fromkeys(installed.apps))
        widgets = list(dict.fromkeys(installed.widgets))
        removed_apps = list(dict.fromkeys(installed.removed_apps))
        removed_widgets = list(dict.fromkeys(installed.removed_widgets))
        next_installed = WebDesktopInstalled(
            apps=apps,
            widgets=widgets,
            removed_apps=removed_apps,
            removed_widgets=removed_widgets,
        )
        self._persist_overlay_installed(webspace, next_installed)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_installed_state(ydoc, txn, next_installed)
        _log.debug(
            "set installed webspace=%s apps=%s widgets=%s",
            webspace,
            apps,
            widgets,
        )

    async def set_installed_async(self, installed: WebDesktopInstalled, webspace_id: Optional[str] = None) -> None:
        """
        Async variant of ``set_installed`` for use from async runtimes.
        """
        webspace = self._resolve_webspace(webspace_id)
        apps = list(dict.fromkeys(installed.apps))
        widgets = list(dict.fromkeys(installed.widgets))
        removed_apps = list(dict.fromkeys(installed.removed_apps))
        removed_widgets = list(dict.fromkeys(installed.removed_widgets))
        next_installed = WebDesktopInstalled(
            apps=apps,
            widgets=widgets,
            removed_apps=removed_apps,
            removed_widgets=removed_widgets,
        )
        self._persist_overlay_installed(webspace, next_installed)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_installed_state(ydoc, txn, next_installed)
        _log.debug(
            "set installed (async) webspace=%s apps=%s widgets=%s",
            webspace,
            apps,
            widgets,
        )

    def set_pinned_widgets(self, pinned_widgets: List[Dict[str, Any]], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_pinned_widgets(pinned_widgets)
        self._persist_overlay_pinned_widgets(webspace, next_pinned)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_pinned_widgets_state(ydoc, txn, next_pinned)
        _log.debug(
            "set pinned widgets webspace=%s count=%s",
            webspace,
            len(next_pinned),
        )

    async def set_pinned_widgets_async(self, pinned_widgets: List[Dict[str, Any]], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_pinned_widgets(pinned_widgets)
        self._persist_overlay_pinned_widgets(webspace, next_pinned)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_pinned_widgets_state(ydoc, txn, next_pinned)
        _log.debug(
            "set pinned widgets (async) webspace=%s count=%s",
            webspace,
            len(next_pinned),
        )

    def set_pinned_applications(
        self, pinned_applications: List[str], webspace_id: Optional[str] = None
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_text_list(pinned_applications)
        self._persist_overlay_pinned_applications(webspace, next_pinned)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_pinned_applications_state(ydoc, txn, next_pinned)
        _log.debug(
            "set pinned applications webspace=%s count=%s",
            webspace,
            len(next_pinned),
        )

    async def set_pinned_applications_async(
        self, pinned_applications: List[str], webspace_id: Optional[str] = None
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_text_list(pinned_applications)
        self._persist_overlay_pinned_applications(webspace, next_pinned)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_pinned_applications_state(ydoc, txn, next_pinned)
        _log.debug(
            "set pinned applications (async) webspace=%s count=%s",
            webspace,
            len(next_pinned),
        )

    def set_topbar(self, topbar: List[Any], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_topbar = _clone_json_list(topbar)
        self._persist_overlay_topbar(webspace, next_topbar)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_topbar_state(ydoc, txn, next_topbar)
        _log.debug("set topbar webspace=%s count=%s", webspace, len(next_topbar))

    async def set_topbar_async(self, topbar: List[Any], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_topbar = _clone_json_list(topbar)
        self._persist_overlay_topbar(webspace, next_topbar)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_topbar_state(ydoc, txn, next_topbar)
        _log.debug("set topbar (async) webspace=%s count=%s", webspace, len(next_topbar))

    def set_page_schema(self, page_schema: Dict[str, Any], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_page_schema = _clone_json_dict(page_schema)
        self._persist_overlay_page_schema(webspace, next_page_schema)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_page_schema_state(ydoc, txn, next_page_schema)
        _log.debug(
            "set page schema webspace=%s widgets=%s",
            webspace,
            len(_clone_json_list(next_page_schema.get("widgets"))),
        )

    async def set_page_schema_async(self, page_schema: Dict[str, Any], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_page_schema = _clone_json_dict(page_schema)
        self._persist_overlay_page_schema(webspace, next_page_schema)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_page_schema_state(ydoc, txn, next_page_schema)
        _log.debug(
            "set page schema (async) webspace=%s widgets=%s",
            webspace,
            len(_clone_json_list(next_page_schema.get("widgets"))),
        )

    def set_icon_order(self, icon_order: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_icon_order = _clone_text_list(icon_order)
        self._persist_overlay_icon_order(webspace, next_icon_order)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_icon_order_state(ydoc, txn, next_icon_order)
        _log.debug("set icon order webspace=%s count=%s", webspace, len(next_icon_order))

    async def set_icon_order_async(self, icon_order: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_icon_order = _clone_text_list(icon_order)
        self._persist_overlay_icon_order(webspace, next_icon_order)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_icon_order_state(ydoc, txn, next_icon_order)
        _log.debug("set icon order (async) webspace=%s count=%s", webspace, len(next_icon_order))

    def set_widget_order(self, widget_order: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_widget_order = _clone_text_list(widget_order)
        self._persist_overlay_widget_order(webspace, next_widget_order)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_widget_order_state(ydoc, txn, next_widget_order)
        _log.debug("set widget order webspace=%s count=%s", webspace, len(next_widget_order))

    async def set_widget_order_async(self, widget_order: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_widget_order = _clone_text_list(widget_order)
        self._persist_overlay_widget_order(webspace, next_widget_order)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_widget_order_state(ydoc, txn, next_widget_order)
        _log.debug("set widget order (async) webspace=%s count=%s", webspace, len(next_widget_order))

    def set_hidden_sections(self, hidden_sections: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_hidden_sections = _clone_text_list(hidden_sections)
        self._persist_overlay_hidden_sections(webspace, next_hidden_sections)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_hidden_sections_state(ydoc, txn, next_hidden_sections)
        _log.debug("set hidden sections webspace=%s count=%s", webspace, len(next_hidden_sections))

    async def set_hidden_sections_async(self, hidden_sections: List[str], webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_hidden_sections = _clone_text_list(hidden_sections)
        self._persist_overlay_hidden_sections(webspace, next_hidden_sections)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_hidden_sections_state(ydoc, txn, next_hidden_sections)
        _log.debug("set hidden sections (async) webspace=%s count=%s", webspace, len(next_hidden_sections))

    def set_snapshot(self, snapshot: WebDesktopSnapshot, webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        self._persist_overlay_installed(webspace, snapshot.installed)
        self._persist_overlay_pinned_widgets(webspace, snapshot.pinned_widgets)
        self._persist_overlay_pinned_applications(webspace, snapshot.pinned_applications)
        self._persist_overlay_topbar(webspace, snapshot.topbar)
        self._persist_overlay_page_schema(webspace, snapshot.page_schema)
        self._persist_overlay_icon_order(webspace, snapshot.icon_order)
        self._persist_overlay_widget_order(webspace, snapshot.widget_order)
        self._persist_overlay_hidden_sections(webspace, snapshot.hidden_sections)
        with _desktop_sync_write_meta():
            with get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_snapshot_state(ydoc, txn, snapshot)
        _log.debug("set desktop snapshot webspace=%s", webspace)

    async def set_snapshot_async(self, snapshot: WebDesktopSnapshot, webspace_id: Optional[str] = None) -> None:
        webspace = self._resolve_webspace(webspace_id)
        self._persist_overlay_installed(webspace, snapshot.installed)
        self._persist_overlay_pinned_widgets(webspace, snapshot.pinned_widgets)
        self._persist_overlay_pinned_applications(webspace, snapshot.pinned_applications)
        self._persist_overlay_topbar(webspace, snapshot.topbar)
        self._persist_overlay_page_schema(webspace, snapshot.page_schema)
        self._persist_overlay_icon_order(webspace, snapshot.icon_order)
        self._persist_overlay_widget_order(webspace, snapshot.widget_order)
        self._persist_overlay_hidden_sections(webspace, snapshot.hidden_sections)
        async with _desktop_async_write_meta():
            async with async_get_ydoc(webspace) as ydoc:
                with ydoc.begin_transaction() as txn:
                    self._apply_snapshot_state(ydoc, txn, snapshot)
        _log.debug("set desktop snapshot (async) webspace=%s", webspace)

    def toggle_install(self, item_type: str, target_id: str, webspace_id: Optional[str] = None) -> None:
        """
        Toggle installation of an app or widget for a given webspace.

        This method performs a synchronous YDoc mutation and is suitable for
        callers that do not operate in an async context.
        """
        webspace = self._resolve_webspace(webspace_id)
        snapshot = self.get_snapshot(webspace)
        current = snapshot.installed
        next_installed = self._next_installed_state(current, item_type, target_id)
        target = str(target_id or "").strip()
        removing_app = item_type == "app" and target in set(current.apps)
        removing_widget = item_type != "app" and str(target_id or "").strip() in set(current.widgets)
        if item_type == "app":
            next_pinned_applications = [
                item for item in snapshot.pinned_applications if item != target
            ]
            if not removing_app and target:
                next_pinned_applications.append(target)
            self.set_pinned_applications(next_pinned_applications, webspace)
            if removing_app:
                self.set_icon_order(
                    [item for item in snapshot.icon_order if item != target], webspace
                )
        if removing_widget:
            self._persist_overlay_pinned_widgets(
                webspace,
                [item for item in snapshot.pinned_widgets if str(item.get("id") or "").strip() != target_id],
            )
            self._persist_overlay_widget_order(
                webspace,
                [item for item in snapshot.widget_order if str(item or "").strip() != target_id],
            )
        self.set_installed(next_installed, webspace)

    async def toggle_install_async(self, item_type: str, target_id: str, webspace_id: Optional[str] = None) -> None:
        """
        Async variant of toggle_install that uses async_get_ydoc and can be
        awaited from async runtimes.
        """
        webspace = self._resolve_webspace(webspace_id)
        async with _desktop_install_lock(webspace):
            snapshot = await self.get_snapshot_async(webspace)
            installed = (
                str(target_id or "").strip() not in set(snapshot.installed.apps)
                if item_type == "app"
                else str(target_id or "").strip() not in set(snapshot.installed.widgets)
            )
            await self._set_install_state_async_unlocked(
                item_type,
                target_id,
                installed=installed,
                webspace=webspace,
                snapshot=snapshot,
            )

    async def set_install_state_async(
        self,
        item_type: str,
        target_id: str,
        *,
        installed: bool,
        webspace_id: Optional[str] = None,
    ) -> None:
        """Idempotently install or remove one desktop item.

        This is the preferred browser/API mutation.  Unlike a toggle, replaying
        the same request after a timeout cannot reverse the accepted action.
        """
        webspace = self._resolve_webspace(webspace_id)
        async with _desktop_install_lock(webspace):
            snapshot = await self.get_snapshot_async(webspace)
            await self._set_install_state_async_unlocked(
                item_type,
                target_id,
                installed=bool(installed),
                webspace=webspace,
                snapshot=snapshot,
            )

    async def _set_install_state_async_unlocked(
        self,
        item_type: str,
        target_id: str,
        *,
        installed: bool,
        webspace: str,
        snapshot: WebDesktopSnapshot,
    ) -> None:
        current = snapshot.installed
        target = str(target_id or "").strip()
        if not target:
            raise ValueError("target_id is required")
        current_items = set(current.apps if item_type == "app" else current.widgets)
        was_installed = target in current_items
        if was_installed == bool(installed):
            _log.info(
                "desktop install state unchanged webspace=%s type=%s target=%s installed=%s",
                webspace,
                item_type,
                target,
                bool(installed),
            )
            return
        next_installed = self._next_installed_state(current, item_type, target)
        removing_app = item_type == "app" and not installed
        removing_widget = item_type != "app" and not installed
        if item_type == "app":
            next_pinned_applications = [
                item for item in snapshot.pinned_applications if item != target
            ]
            if installed:
                next_pinned_applications.append(target)
            await self.set_pinned_applications_async(next_pinned_applications, webspace)
            if removing_app:
                await self.set_icon_order_async(
                    [item for item in snapshot.icon_order if item != target], webspace
                )
        if removing_widget:
            self._persist_overlay_pinned_widgets(
                webspace,
                [item for item in snapshot.pinned_widgets if str(item.get("id") or "").strip() != target_id],
            )
            self._persist_overlay_widget_order(
                webspace,
                [item for item in snapshot.widget_order if str(item or "").strip() != target_id],
            )
        await self.set_installed_async(next_installed, webspace)
        _log.info(
            "desktop install state changed webspace=%s type=%s target=%s installed=%s previous=%s",
            webspace,
            item_type,
            target,
            bool(installed),
            was_installed,
        )

    def toggle_install_with_live_room(
        self,
        item_type: str,
        target_id: str,
        webspace_id: Optional[str] = None,
    ) -> None:
        """
        Toggle installation while also attempting to mutate an in-memory YDoc
        room if one is currently attached for the target webspace.

        This ensures that all connected browsers see an immediate optimistic
        update, even if the on-disk YStore write happens asynchronously.
        """
        webspace = self._resolve_webspace(webspace_id)
        snapshot = self.get_snapshot(webspace)
        current = snapshot.installed
        next_installed = self._next_installed_state(current, item_type, target_id)
        target = str(target_id or "").strip()
        removing_app = item_type == "app" and target in set(current.apps)
        removing_widget = item_type != "app" and str(target_id or "").strip() in set(current.widgets)
        next_pinned_applications = (
            [item for item in snapshot.pinned_applications if item != target]
            if item_type == "app"
            else snapshot.pinned_applications
        )
        if item_type == "app" and not removing_app and target:
            next_pinned_applications.append(target)
        next_icon_order = (
            [item for item in snapshot.icon_order if item != target]
            if removing_app
            else snapshot.icon_order
        )
        next_pinned_widgets = (
            [item for item in snapshot.pinned_widgets if str(item.get("id") or "").strip() != target_id]
            if removing_widget
            else snapshot.pinned_widgets
        )
        next_widget_order = (
            [item for item in snapshot.widget_order if str(item or "").strip() != target_id]
            if removing_widget
            else snapshot.widget_order
        )
        self._persist_overlay_installed(webspace, next_installed)
        if item_type == "app":
            self._persist_overlay_pinned_applications(webspace, next_pinned_applications)
        if removing_app:
            self._persist_overlay_icon_order(webspace, next_icon_order)
        if removing_widget:
            self._persist_overlay_pinned_widgets(webspace, next_pinned_widgets)
            self._persist_overlay_widget_order(webspace, next_widget_order)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_installed_state(doc, txn, next_installed)
            if item_type == "app":
                self._apply_pinned_applications_state(
                    doc, txn, next_pinned_applications
                )
            if removing_app:
                self._apply_icon_order_state(doc, txn, next_icon_order)
            if removing_widget:
                self._apply_pinned_widgets_state(doc, txn, next_pinned_widgets)
                self._apply_widget_order_state(doc, txn, next_widget_order)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug(
                "mutate_live_room skipped for toggle webspace=%s type=%s target=%s",
                webspace,
                item_type,
                target_id,
            )

        async def _persist_toggle() -> None:
            await self.set_installed_async(next_installed, webspace)
            if item_type == "app":
                await self.set_pinned_applications_async(
                    next_pinned_applications, webspace
                )
            if removing_app:
                await self.set_icon_order_async(next_icon_order, webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_persist_toggle())
        else:
            loop.create_task(
                _persist_toggle(),
                name=f"web-desktop-toggle-{webspace}",
            )

    def set_installed_with_live_room(
        self,
        installed: WebDesktopInstalled,
        webspace_id: Optional[str] = None,
    ) -> None:
        """
        Set the installed set while also attempting to update an in-memory
        YDoc room so that connected browsers see the change immediately.

        Intended for restoration flows (e.g. after YJS reload) rather
        than direct user actions.
        """
        webspace = self._resolve_webspace(webspace_id)
        apps = list(dict.fromkeys(installed.apps))
        widgets = list(dict.fromkeys(installed.widgets))
        next_installed = WebDesktopInstalled(
            apps=apps,
            widgets=widgets,
            removed_apps=list(dict.fromkeys(installed.removed_apps)),
            removed_widgets=list(dict.fromkeys(installed.removed_widgets)),
        )
        self._persist_overlay_installed(webspace, next_installed)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_installed_state(doc, txn, next_installed)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_installed webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_installed_async(next_installed, webspace))
        else:
            loop.create_task(
                self.set_installed_async(next_installed, webspace),
                name=f"web-desktop-set-installed-{webspace}",
            )

    def set_pinned_widgets_with_live_room(
        self,
        pinned_widgets: List[Dict[str, Any]],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_pinned_widgets(pinned_widgets)
        self._persist_overlay_pinned_widgets(webspace, next_pinned)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_pinned_widgets_state(doc, txn, next_pinned)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_pinned_widgets webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_pinned_widgets_async(next_pinned, webspace))
        else:
            loop.create_task(
                self.set_pinned_widgets_async(next_pinned, webspace),
                name=f"web-desktop-set-pinned-{webspace}",
            )

    def set_pinned_applications_with_live_room(
        self,
        pinned_applications: List[str],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_pinned = _clone_text_list(pinned_applications)
        self._persist_overlay_pinned_applications(webspace, next_pinned)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_pinned_applications_state(doc, txn, next_pinned)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if live_applied:
            # The room-owner callback persists and broadcasts the mutation.
            # Scheduling the detached writer as well lets rapid unpin/pin
            # operations complete out of order and restore the older value.
            return
        _log.debug(
            "mutate_live_room skipped for set_pinned_applications webspace=%s",
            webspace,
        )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_pinned_applications_async(next_pinned, webspace))
        else:
            loop.create_task(
                self.set_pinned_applications_async(next_pinned, webspace),
                name=f"web-desktop-set-pinned-applications-{webspace}",
            )

    def _commit_application_pins(self, edits: list[DesktopApplicationPinEdit]) -> dict[str, bool]:
        """Commit authorized pin edits together, then project each affected room."""
        from adaos.services.application_launcher_events import publish_application_dashboard_pin_changed

        reconciled = {}
        changed_applications: dict[str, tuple[str, ...]] = {}

        def patch(overlay: dict[str, Any], *, edit: DesktopApplicationPinEdit) -> None:
            snapshot, selected = edit.snapshot, edit.selected
            editable = {ref for aliases in edit.application_aliases.values() for ref in aliases}
            selected_refs = set(selected)
            desktop = overlay.setdefault("desktop", {})
            before = set(workspace_index.effective_application_pins(desktop))
            installed = _coerce_dict(desktop.get("installed", snapshot.installed.to_dict()))
            existing_apps = _clone_text_list(installed.get("apps"))
            reconciled[edit.workspace.workspace_id] = bool(selected_refs.difference(existing_apps))
            installed["apps"] = list(dict.fromkeys([*existing_apps, *selected]))
            installed["removedApps"] = [ref for ref in _clone_text_list(installed.get("removedApps"))
                                        if ref not in selected_refs]
            pins = _clone_text_list(desktop.get("pinnedApplications", snapshot.pinned_applications))
            retained = [ref for ref in pins if ref not in editable or ref in selected_refs]
            desktop["installed"] = installed
            desktop["pinnedApplications"] = list(dict.fromkeys([*retained, *selected]))
            after = set(desktop["pinnedApplications"])
            changed_applications[edit.workspace.workspace_id] = tuple(
                application_id for application_id, aliases in edit.application_aliases.items()
                if before.isdisjoint(aliases) != after.isdisjoint(aliases)
            )
            if edit.update_icon_order:
                current = _clone_text_list(desktop.get("iconOrder", getattr(snapshot, "icon_order", ())))
                desktop["iconOrder"] = [*selected, *(ref for ref in current if ref not in editable)]

        workspace_index.patch_existing_workspace_overlays([
            (edit.workspace, partial(patch, edit=edit)) for edit in edits
        ])
        for edit in edits:
            room = edit.workspace.workspace_id
            for application_id in changed_applications.get(room, ()):
                publish_application_dashboard_pin_changed(application_id, room)
            self._project_current_application_pins(room)
        return reconciled

    def _project_current_application_pins(self, webspace: str) -> None:
        def apply(doc: Any, txn: Any, row: workspace_index.WebspaceManifest | None) -> None:
            if row is None or not row.has_installed_overlay or not row.has_pinned_applications_overlay:
                return
            installed = row.installed_overlay or {}
            self._apply_installed_state(doc, txn, WebDesktopInstalled(
                apps=_clone_text_list(installed.get("apps")), widgets=_clone_text_list(installed.get("widgets")),
            ))
            self._apply_pinned_applications_state(doc, txn, row.pinned_applications_overlay)
            if row.has_icon_order_overlay:
                self._apply_icon_order_state(doc, txn, row.icon_order_overlay)

        def mutate(doc: Any, txn: Any) -> None:
            apply(doc, txn, workspace_index.observe_workspace_manifest(webspace))

        if mutate_live_room(webspace, mutate, root_names=["data", "ui"], source="io_web.desktop",
                            owner="core:desktop", channel="core.desktop.live_room"):
            return

        async def project() -> None:
            from adaos.services.yjs.sidecar_authority import SidecarYjsAuthorityError

            for attempt in range(2):
                try:
                    async with _desktop_async_write_meta():
                        async with async_get_ydoc(webspace, load_mark_roots=["data", "ui"]) as doc:
                            row = await asyncio.to_thread(workspace_index.observe_workspace_manifest, webspace)
                            with doc.begin_transaction() as txn:
                                apply(doc, txn, row)
                    return
                except SidecarYjsAuthorityError as exc:
                    if attempt == 0 and str(exc) == "sidecar_authority_update_409":
                        continue
                    _log.warning("Application pin projection deferred webspace=%s reason=%s", webspace, exc)
                    return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(project())
        else:
            loop.create_task(project(), name=f"web-desktop-project-application-pins-{webspace}")

    def set_topbar_with_live_room(
        self,
        topbar: List[Any],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_topbar = _clone_json_list(topbar)
        self._persist_overlay_topbar(webspace, next_topbar)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_topbar_state(doc, txn, next_topbar)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_topbar webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_topbar_async(next_topbar, webspace))
        else:
            loop.create_task(
                self.set_topbar_async(next_topbar, webspace),
                name=f"web-desktop-set-topbar-{webspace}",
            )

    def set_page_schema_with_live_room(
        self,
        page_schema: Dict[str, Any],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_page_schema = _clone_json_dict(page_schema)
        self._persist_overlay_page_schema(webspace, next_page_schema)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_page_schema_state(doc, txn, next_page_schema)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_page_schema webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_page_schema_async(next_page_schema, webspace))
        else:
            loop.create_task(
                self.set_page_schema_async(next_page_schema, webspace),
                name=f"web-desktop-set-page-schema-{webspace}",
            )

    def set_icon_order_with_live_room(
        self,
        icon_order: List[str],
        webspace_id: Optional[str] = None,
        *,
        visible: frozenset[str] | None = None,
    ) -> None:
        from adaos.services.desktop_access import authorize_desktop_change

        webspace = self._resolve_webspace(webspace_id)
        next_icon_order = _clone_text_list(icon_order)
        authorize_desktop_change(webspace, "desktop.layout.reorder")
        workspace_index.set_workspace_icon_order_overlay(webspace, next_icon_order, visible=visible)

        def mutate(doc: Any, txn: Any) -> None:
            current = workspace_index.observe_workspace_manifest(webspace)
            if current is not None:
                self._apply_icon_order_state(doc, txn, current.icon_order_overlay)

        live_applied = mutate_live_room(
            webspace,
            mutate,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if live_applied:
            return
        _log.debug("mutate_live_room skipped for set_icon_order webspace=%s", webspace)

        async def project() -> None:
            async with _desktop_async_write_meta():
                async with async_get_ydoc(webspace) as doc:
                    current = await asyncio.to_thread(workspace_index.observe_workspace_manifest, webspace)
                    if current is not None:
                        with doc.begin_transaction() as txn:
                            self._apply_icon_order_state(doc, txn, current.icon_order_overlay)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(project())
        else:
            loop.create_task(
                project(),
                name=f"web-desktop-set-icon-order-{webspace}",
            )

    def set_widget_order_with_live_room(
        self,
        widget_order: List[str],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_widget_order = _clone_text_list(widget_order)
        self._persist_overlay_widget_order(webspace, next_widget_order)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_widget_order_state(doc, txn, next_widget_order)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_widget_order webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_widget_order_async(next_widget_order, webspace))
        else:
            loop.create_task(
                self.set_widget_order_async(next_widget_order, webspace),
                name=f"web-desktop-set-widget-order-{webspace}",
            )

    def set_hidden_sections_with_live_room(
        self,
        hidden_sections: List[str],
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        next_hidden_sections = _clone_text_list(hidden_sections)
        self._persist_overlay_hidden_sections(webspace, next_hidden_sections)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_hidden_sections_state(doc, txn, next_hidden_sections)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_hidden_sections webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_hidden_sections_async(next_hidden_sections, webspace))
        else:
            loop.create_task(
                self.set_hidden_sections_async(next_hidden_sections, webspace),
                name=f"web-desktop-set-hidden-sections-{webspace}",
            )

    def set_snapshot_with_live_room(
        self,
        snapshot: WebDesktopSnapshot,
        webspace_id: Optional[str] = None,
    ) -> None:
        webspace = self._resolve_webspace(webspace_id)
        self._persist_overlay_installed(webspace, snapshot.installed)
        self._persist_overlay_pinned_widgets(webspace, snapshot.pinned_widgets)
        self._persist_overlay_pinned_applications(webspace, snapshot.pinned_applications)
        self._persist_overlay_topbar(webspace, snapshot.topbar)
        self._persist_overlay_page_schema(webspace, snapshot.page_schema)
        self._persist_overlay_icon_order(webspace, snapshot.icon_order)
        self._persist_overlay_widget_order(webspace, snapshot.widget_order)
        self._persist_overlay_hidden_sections(webspace, snapshot.hidden_sections)

        def _mutator(doc: Any, txn: Any) -> None:
            self._apply_snapshot_state(doc, txn, snapshot)

        live_applied = mutate_live_room(
            webspace,
            _mutator,
            root_names=["data", "ui"],
            source="io_web.desktop",
            owner="core:desktop",
            channel="core.desktop.live_room",
        )
        if not live_applied:
            _log.debug("mutate_live_room skipped for set_snapshot webspace=%s", webspace)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.set_snapshot_async(snapshot, webspace))
        else:
            loop.create_task(
                self.set_snapshot_async(snapshot, webspace),
                name=f"web-desktop-set-snapshot-{webspace}",
            )
