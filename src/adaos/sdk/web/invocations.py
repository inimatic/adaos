"""Passive invocation status for the verified local Desktop SDK binding."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Annotated, Any

from adaos.domain.invocation import normalize_idempotency_key
from adaos.domain.personalization_access import ScopeRef
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.contracts import public_contract
from adaos.services.desktop_access import DesktopAccessService
from adaos.services.invocation_journal import InvocationJournal, RESULT_SCHEMA
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.yjs.webspace import coerce_webspace_id
from ._desktop_read_binding import local_desktop_read_binding


@public_contract(
    permissions=("workspace.read",),
    effects=("desktop_invocation_read",),
    errors=("invalid_invocation_address", "desktop_authority_unavailable", "invocation_not_found",
            "invocation_observation_unavailable"),
    boundedness={"kind": "addressed_read", "maximum_items": 1},
    stability="experimental",
    runtime_support={"sdk_ingress": "verified_local_desktop_subnet", "read_modes": ["current"],
                     "observation_schema": RESULT_SCHEMA, "execution_or_mutation_authority": False,
                     "application_invocation_mapping": "unsupported",
                     "root_mcp_personalization_mapping": "unsupported"},
)
def webspace_invocation_observe(
    webspace_id: Annotated[str, {"minLength": 1, "maxLength": 256}],
    *,
    invocation_id: Annotated[str, {"pattern": "^inv:[0-9a-f]{32}$"}] | None = None,
    idempotency_key: Annotated[str, {"minLength": 1, "maxLength": 512}] | None = None,
) -> Annotated[dict[str, Any], {"$ref": "https://adaos.dev/abi/invocation.result.v1.schema.json"}]:
    """Read the current redacted receipt by invocation ID or idempotency key.

    The receipt is scoped to the current Desktop attachment and original
    subject. This read exposes the same status, attempt and result digest as
    Desktop operation observation.
    """
    if (not isinstance(webspace_id, str) or not 1 <= len(webspace_id) <= 256
            or coerce_webspace_id(webspace_id) != webspace_id
            or (invocation_id is None) == (idempotency_key is None)):
        raise ValueError("invalid_invocation_address")
    if invocation_id is not None and (not isinstance(invocation_id, str)
                                      or not re.fullmatch(r"inv:[0-9a-f]{32}", invocation_id)):
        raise ValueError("invalid_invocation_address")
    key = None
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 512:
            raise ValueError("invalid_invocation_address")
        key = normalize_idempotency_key(idempotency_key)
        if not key:
            raise ValueError("invalid_invocation_address")

    binding = local_desktop_read_binding()
    if binding == "denied":
        raise CallerAccessDenied("desktop_authority_unavailable")
    if isinstance(binding, str):
        raise RuntimeError("invocation_observation_unavailable")
    desktop_principal, _ = binding
    ctx = require_ctx("sdk.web.webspace_invocation_observe")
    desktop = DesktopAccessService()
    try:
        with desktop.access.read_batch():
            desktop.require_attachment(desktop_principal, webspace_id)
            principal = desktop.invocation_principal(desktop_principal)
    except (CallerAccessDenied, ValueError) as exc:
        raise CallerAccessDenied("desktop_authority_unavailable") from exc

    state_dir = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
    journal = InvocationJournal(state_dir)
    observed = journal.observe(principal, ScopeRef("webspace", webspace_id), invocation_id=invocation_id, key=key)
    if observed is None:
        raise LookupError("invocation_not_found")
    return journal.project_result(observed)
