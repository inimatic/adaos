"""Local invalidation of the current subject's Home launchers."""

from contextvars import Context
import logging

from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit


APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC = "core.desktop.application_launchers.changed"
_log = logging.getLogger(__name__)


def publish_application_launcher_access_changed(subject_ref: str) -> None:
    # The Desktop event boundary uses the subject for delivery, then drops it.
    # Start with a fresh context so invocation correlation stays private.
    try:
        Context().run(emit, get_ctx().bus, APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC,
                      {"subject_ref": subject_ref}, "applications.access")
    except Exception:
        _log.debug("Could not notify Home of committed Application access", exc_info=True)
