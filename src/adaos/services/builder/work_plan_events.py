"""Notify open boards after the authoritative plan, repair or ticket store committed."""

import logging
import time
from pathlib import Path

from adaos.domain import Event
from adaos.services.agent_context import get_ctx
from adaos.services.runtime_paths import current_authority_state_dir


WORK_PLAN_CHANGED = "builder.work_plan.changed"
_log = logging.getLogger(__name__)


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
        if bus is not None:
            bus.publish(Event(type=WORK_PLAN_CHANGED, payload={}, source="builder.work_plan", ts=time.time()))
    except Exception:
        _log.debug("Work plan notification unavailable after commit", exc_info=True)
