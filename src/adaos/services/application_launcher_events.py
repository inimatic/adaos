"""Local invalidation signals for Desktop Application observations."""

from collections.abc import Iterable
from contextvars import Context
import logging
from pathlib import Path

from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit


APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC = "core.desktop.application_launchers.changed"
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
