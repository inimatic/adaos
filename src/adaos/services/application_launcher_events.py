"""Local invalidation signals for Desktop Application observations."""

from collections.abc import Iterable
from contextvars import Context
import logging
from pathlib import Path

from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit


APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC = "core.desktop.application_launchers.changed"
WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC = "core.desktop.application_pins.changed"
APPLICATION_ACCESS_CHANGED_TOPIC = "core.application.access.changed"
APPLICATION_CATALOG_CHANGED_TOPICS = {
    "installed": "core.application.catalog.installed.changed",
    "marketplace": "core.application.catalog.marketplace.changed",
}
_log = logging.getLogger(__name__)


def publish_application_launcher_access_changed(subject_ref: str) -> None:
    # The Desktop event boundary uses the subject for delivery, then drops it.
    # Start with a fresh context so invocation correlation stays private.
    try:
        Context().run(emit, get_ctx().bus, APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC,
                      {"subject_ref": subject_ref}, "applications.access")
    except Exception:
        _log.debug("Could not notify Home of committed Application access", exc_info=True)


def publish_workspace_application_pins_changed(webspace_id: str) -> None:
    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        Context().run(emit, owner.bus, WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC,
                      {"webspace_id": webspace_id}, "workspaces.index")
    except Exception:
        _log.debug("Could not notify Desktop of committed Home pins", exc_info=True)


def publish_application_dashboard_pin_changed(application_id: str, webspace_id: str) -> None:
    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC

    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        Context().run(emit, owner.bus, APPLICATION_DASHBOARD_CHANGED_TOPIC,
                      {"application_id": application_id, "webspace_id": webspace_id}, "desktop.applications")
    except Exception:
        _log.debug("Could not notify the Application Dashboard of a Home pin", exc_info=True)


def publish_application_access_changed(state_dir: Path, application_id: str) -> None:
    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        if Path(owner.paths.state_dir()).resolve() != state_dir.resolve():
            return
        Context().run(emit, owner.bus, APPLICATION_ACCESS_CHANGED_TOPIC,
                      {"application_id": application_id}, "applications.access")
    except Exception:
        _log.debug("Could not notify the Application access reader of a committed grant", exc_info=True)


def publish_application_catalog_changed(state_dir: Path, views: Iterable[str]) -> None:
    """Wake Desktop readers after the corresponding owner commit."""
    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        if Path(owner.paths.state_dir()).resolve() != state_dir.resolve():
            return
        for view in views:
            Context().run(emit, owner.bus, APPLICATION_CATALOG_CHANGED_TOPICS[view], {}, "applications.registry")
    except Exception:
        _log.debug("Could not notify Desktop of a committed catalog change", exc_info=True)
