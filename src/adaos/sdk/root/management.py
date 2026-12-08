"""Operator actions on the Global Root selected by Root Management."""
from __future__ import annotations

from typing import Any, Protocol

__all__ = ["set_llm_concurrency"]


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
