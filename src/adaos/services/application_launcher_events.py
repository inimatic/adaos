"""Local invalidation signals for Desktop Application observations."""

import asyncio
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
_CATALOG_RECHECK_SECONDS = 1.0
_catalog_wakes: dict[Path, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}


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
    _publish_application_change(state_dir, application_id, APPLICATION_ACCESS_CHANGED_TOPIC, "applications.access")


def publish_application_dashboard_changed(state_dir: Path, application_id: str) -> None:
    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC

    _publish_application_change(state_dir, application_id, APPLICATION_DASHBOARD_CHANGED_TOPIC, "applications.registry")


def _publish_application_change(state_dir: Path, application_id: str, topic: str, source: str) -> None:
    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        if Path(owner.paths.state_dir()).resolve() != state_dir.resolve():
            return
        Context().run(emit, owner.bus, topic, {"application_id": application_id}, source)
    except Exception:
        _log.debug("Could not notify the Desktop reader of a committed Application change topic=%s", topic, exc_info=True)


def publish_application_catalog_changed(state_dir: Path, views: Iterable[str]) -> None:
    """Wake Desktop readers after the corresponding owner commit."""
    wake = _catalog_wakes.get(Path(state_dir).absolute())
    if wake is not None:
        loop, event = wake
        try:
            loop.call_soon_threadsafe(event.set)
            return
        except RuntimeError:
            pass
    try:
        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        if Path(owner.paths.state_dir()).resolve() != state_dir.resolve():
            return
        _emit_catalog_wakes(owner, views)
    except Exception:
        _log.debug("Could not notify Desktop of a committed catalog change", exc_info=True)


def _emit_catalog_wakes(owner, views: Iterable[str]) -> None:
    for view in views:
        Context().run(emit, owner.bus, APPLICATION_CATALOG_CHANGED_TOPICS[view], {}, "applications.registry")


async def observe_application_catalog_events(owner) -> None:
    """Relay committed catalog changes from Core and other local writers."""
    from .application_registry_projection import ApplicationRegistryProjection
    from .applications.registry_navigation import NavigationProjectionUnavailable
    from .runtime_identity import runtime_shared_state_write_authorized

    state_dir = Path(owner.paths.state_dir()).absolute()
    navigation = ApplicationRegistryProjection(state_dir).navigation
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    wake = loop, event
    _catalog_wakes[state_dir] = wake
    previous = None
    try:
        while True:
            event.clear()
            delay = _CATALOG_RECHECK_SECONDS
            if runtime_shared_state_write_authorized():
                try:
                    observation = await asyncio.to_thread(navigation.catalog_wake_checkpoint, previous)
                    if observation is not None:
                        current, views = observation
                        _emit_catalog_wakes(owner, views)
                        previous = current
                except NavigationProjectionUnavailable:
                    _log.debug("Application catalog wake deferred", exc_info=True)
                except Exception:
                    _log.warning("Application catalog wake could not be published", exc_info=True)
                    delay = 15.0
            try:
                await asyncio.wait_for(event.wait(), timeout=delay)
            except TimeoutError:
                pass
    finally:
        if _catalog_wakes.get(state_dir) is wake:
            _catalog_wakes.pop(state_dir, None)
