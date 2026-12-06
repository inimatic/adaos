"""Notify open boards after the authoritative plan, repair or ticket store committed."""

import logging
import os
import time
from pathlib import Path
from uuid import uuid4

from adaos.domain import Event
from adaos.services.agent_context import get_ctx
from adaos.services.artifact_pipeline.storage import atomic_write_json, read_atomic_json
from adaos.services.runtime_paths import current_authority_state_dir


WORK_PLAN_CHANGED = "builder.work_plan.changed"
_log = logging.getLogger(__name__)


def _relay_path(state_dir: Path) -> Path:
    return Path(state_dir) / "builder" / "work_plan_notification.json"


def relay_work_plan_change(state_dir: Path, bus, previous: str | None) -> str | None:
    """Deliver the latest worker invalidation on the Hub's browser-facing bus."""
    try:
        record = read_atomic_json(_relay_path(state_dir))
    except FileNotFoundError:
        return previous
    except (OSError, ValueError):
        _log.debug("Cannot read the latest work plan notification", exc_info=True)
        return previous
    revision = record.get("revision") if isinstance(record, dict) else None
    if not isinstance(revision, str) or not revision:
        return previous
    if revision != previous and record.get("pid") != os.getpid():
        bus.publish(Event(type=WORK_PLAN_CHANGED, payload={}, source="builder.work_plan", ts=time.time()))
    return revision


def notify_work_plan_changed(state_dir: Path) -> None:
    try:
        ctx = get_ctx()
    except RuntimeError:
        return
    try:
        if Path(state_dir).resolve() != current_authority_state_dir().resolve():
            return
        # A subscriber can only get ticket contents by reading its publisher's board.
        bus = getattr(getattr(ctx, "authority_context", None) or ctx, "bus", None)
        # Detached workers have a private bus. This coalesced wakeup also survives
        # their exit and a Hub restart; the actual state stays in the owning stores.
        try:
            atomic_write_json(_relay_path(state_dir), {"revision": uuid4().hex, "pid": os.getpid()})
        except OSError:
            _log.warning("Work plan notification could not be saved for the Hub relay", exc_info=True)
        if bus is not None:
            bus.publish(Event(type=WORK_PLAN_CHANGED, payload={}, source="builder.work_plan", ts=time.time()))
    except Exception:
        _log.debug("Work plan notification unavailable after commit", exc_info=True)
