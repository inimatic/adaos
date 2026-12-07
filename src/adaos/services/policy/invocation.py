"""Trusted tool-invocation identity bound by Core ingress.

Request identity is transport metadata, not an application argument.  Skills may
read it through :mod:`adaos.sdk.access`, but only trusted HTTP, authenticated
dialog transport or authenticated subnet RPC ingress is allowed to bind it.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from typing import Any, Iterator


_INVOCATION: ContextVar[dict[str, str | None] | None] = ContextVar(
    "adaos_verified_invocation",
    default=None,
)


def current_invocation() -> dict[str, Any] | None:
    """Return a defensive copy of the current verified ingress identity."""

    value = _INVOCATION.get()
    return dict(value) if value is not None else None


def dialog_source_message_id(webspace_id: str) -> str | None:
    """Address a human message by the authenticated transport event, including its scope."""
    invocation = current_invocation() or {}
    actor = invocation.get("conversation_actor_id")
    event = invocation.get("idempotency_key") or invocation.get("request_id")
    if not actor or not event or not webspace_id or invocation.get("webspace_id") != webspace_id:
        return None
    address = json.dumps([webspace_id, actor, event], ensure_ascii=True, separators=(",", ":"))
    return "m.dialog." + hashlib.sha256(address.encode()).hexdigest()


@contextmanager
def verified_invocation(
    *,
    request_id: str | None,
    idempotency_key: str | None,
    webspace_id: str | None = None,
    conversation_actor_id: str | None = None,
    conversation_focus_ref: str | None = None,
    interaction_response_id: str | None = None,
) -> Iterator[None]:
    """Bind request identity and addressed webspace at trusted ingress."""

    value = {
        "request_id": str(request_id or "").strip() or None,
        "idempotency_key": str(idempotency_key or "").strip() or None,
    }
    bound_webspace = str(webspace_id or "").strip()
    if bound_webspace:
        value["webspace_id"] = bound_webspace
    if interaction_response_id:
        value["interaction_response_id"] = interaction_response_id
    if conversation_actor_id:
        value["conversation_actor_id"] = conversation_actor_id
        if conversation_focus_ref:
            value["conversation_focus_ref"] = conversation_focus_ref
    marker = _INVOCATION.set(value)
    try:
        yield
    finally:
        _INVOCATION.reset(marker)


__all__ = ["current_invocation", "verified_invocation"]
