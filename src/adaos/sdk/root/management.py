"""Operator actions on the Global Root selected by Root Management."""
from __future__ import annotations

from typing import Any, Protocol

__all__ = ["require_operator", "set_llm_concurrency"]


def require_operator() -> None:
    """Require the authenticated owner on the Hub holding the Root operator connection.

    Root independently validates the operator credential on every request.
    Scheduling facts may be returned only to this private management invocation.
    """
    from adaos.services.agent_context import get_ctx
    from adaos.services.personalization_runtime import current_user_id
    from adaos.services.policy.caller import CallerAccessDenied, current_caller
    from adaos.services.policy.invocation import current_invocation

    principal = current_caller()
    if (principal is None or principal.kind != "user"
            or (current_invocation() or {}).get("conversation_actor_id")):
        raise CallerAccessDenied("root_operator_required")
    ctx = get_ctx()
    if principal.id != current_user_id(getattr(ctx, "authority_context", None) or ctx):
        raise CallerAccessDenied("root_operator_required")


class _OperatorClient(Protocol):
    def request(self, method: str, path: str, *, json: dict[str, int]) -> Any: ...


def set_llm_concurrency(concurrency: int, *, client: _OperatorClient) -> dict[str, Any]:
    """Set Root's shared LLM slot limit with the caller's authenticated operator client.

    Root Management supplies its existing client after the operator write grant.
    Root validates the current upper bound. Returns the confirmed scheduling
    snapshot, including active and queued counts. Transport and policy errors
    propagate to the caller.
    """
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive whole number")
    response = client.request("POST", "/v1/root_mgmnt/llm/scheduling", json={"concurrency": concurrency})
    saved = response.get("llm_scheduling") if isinstance(response, dict) and response.get("ok") is True else None
    if not isinstance(saved, dict) or saved.get("available") is not True or type(saved.get("concurrency")) is not int or saved["concurrency"] != concurrency:
        raise ValueError("Root did not confirm the requested LLM concurrency")
    return saved
