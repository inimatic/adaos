from __future__ import annotations

"""
High-level helpers for interacting with the web desktop and web IO.

These functions provide a thin, LLM-friendly facade over internal
services such as :class:`adaos.services.io_web.WebDesktopService`.
Skills should use this layer instead of touching YDoc or Yjs APIs
directly.
"""

from .desktop import (
    desktop_get_installed,
    desktop_get_icon_media,
    desktop_get_pinned_applications,
    desktop_set_icon_media,
    desktop_get_snapshot,
    desktop_get_pinned_widgets,
    desktop_get_topbar,
    desktop_get_page_schema,
    desktop_set_installed,
    desktop_set_pinned_applications,
    desktop_set_pinned_widgets,
    desktop_set_topbar,
    desktop_set_page_schema,
    desktop_set_snapshot,
    desktop_toggle_install,
    desktop_toggle_app,
    desktop_toggle_widget,
)
from .application import (
    application_get_installed,
    application_get_pinned_panels,
    application_get_snapshot,
    application_set_installed,
    application_set_pinned_panels,
    application_set_snapshot,
    application_toggle_application,
    application_toggle_install,
)
from .webspace import (
    webspace_list,
    webspace_describe,
    webspace_validate,
    webspace_create,
    webspace_rename,
    webspace_delete,
    webspace_refresh,
    webspace_set_home,
    webspace_go_home,
    webspace_ensure_dev,
)
from .workspace_registry import webspace_registry_get, webspace_registry_query
from .application_launcher import webspace_application_launcher_observe
from .invocations import webspace_invocation_observe
from .yjs import webspace_ydoc, webspace_read_ydoc, webspace_ydoc_sync
from .ui_contract import (
    diagnostic_catalog,
    implementation_binding_contract,
    modal_domain_contract,
    modal_domain_state,
    modal_interface,
    modal_ownership_contract,
    modal_route,
    navigate_action,
    navigate_modal_action,
    param_schema,
    skill_interface,
    skill_view,
    validate_webui,
)

__all__ = [
    "desktop_toggle_install",
    "desktop_toggle_app",
    "desktop_toggle_widget",
    "application_toggle_install",
    "application_toggle_application",
    "application_get_installed",
    "application_get_snapshot",
    "application_set_installed",
    "application_get_pinned_panels",
    "application_set_pinned_panels",
    "application_set_snapshot",
    "desktop_get_installed",
    "desktop_get_icon_media",
    "desktop_get_pinned_applications",
    "desktop_set_icon_media",
    "desktop_get_snapshot",
    "desktop_set_installed",
    "desktop_set_pinned_applications",
    "desktop_get_pinned_widgets",
    "desktop_set_pinned_widgets",
    "desktop_get_topbar",
    "desktop_get_page_schema",
    "desktop_set_topbar",
    "desktop_set_page_schema",
    "desktop_set_snapshot",
    "webspace_list",
    "webspace_registry_query",
    "webspace_registry_get",
    "webspace_application_launcher_observe",
    "webspace_invocation_observe",
    "webspace_describe",
    "webspace_validate",
    "webspace_create",
    "webspace_rename",
    "webspace_delete",
    "webspace_refresh",
    "webspace_set_home",
    "webspace_go_home",
    "webspace_ensure_dev",
    "webspace_ydoc",
    "webspace_read_ydoc",
    "webspace_ydoc_sync",
    "diagnostic_catalog",
    "implementation_binding_contract",
    "modal_domain_contract",
    "modal_domain_state",
    "modal_interface",
    "modal_ownership_contract",
    "modal_route",
    "navigate_action",
    "navigate_modal_action",
    "param_schema",
    "skill_interface",
    "skill_view",
    "validate_webui",
]
