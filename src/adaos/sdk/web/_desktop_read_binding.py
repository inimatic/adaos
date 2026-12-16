"""Map an already verified local Desktop caller, never an argument identity."""
from __future__ import annotations

from typing import Literal

from adaos.domain.personalization_access import ScopeRef
from adaos.services.desktop_access import DesktopPrincipal


DesktopReadFailure = Literal["denied", "unsupported", "unavailable"]


def local_desktop_read_binding() -> tuple[DesktopPrincipal, ScopeRef] | DesktopReadFailure:
    """The deliberately narrow shared SDK profile for local Desktop reads.

    An Application invocation, Root MCP, device or service caller is not a
    Desktop entitlement. Do not fill in absent or narrower effective scopes.
    Each consumer must still apply the actual current resource policy.
    """
    from adaos.services.node_config import load_config
    from adaos.services.personalization_runtime import current_subnet_id
    from adaos.services.policy.caller import current_caller, current_caller_scope
    from adaos.services.policy.invocation import current_envelope

    actor = current_caller()
    if actor is None or actor.kind not in {"user", "session"} or current_envelope() is not None:
        return "denied"
    try:
        scope = ScopeRef("subnet", current_subnet_id())
        if current_caller_scope() != scope:
            return "denied"
        if str(getattr(load_config(), "role", "")).strip().lower() != "hub":
            return "unsupported"
        return DesktopPrincipal(actor, actor.id if actor.kind == "session" else None), scope
    except (OSError, RuntimeError, ValueError):
        return "unavailable"
