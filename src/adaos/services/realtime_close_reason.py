"""Bounded close-reason contract shared by local and routed carrier adapters."""
from __future__ import annotations

import re

from adaos.services.log_redaction import redact_log_text


def safe_realtime_close_reason(reason: object, *, fallback: str = "upstream_closed") -> str:
    value = str(reason or "").strip()
    # Only the existing reason token and one typed decimal retry lease may
    # travel across carriers. Never forward free text, credentials or URLs.
    if (
        len(value) > 120
        or value.startswith("adaos-desktop-v1.")
        or not re.fullmatch(r"[A-Za-z0-9_.:-]+(?:;retry_after_ms=[0-9]{1,9})?", value)
        or redact_log_text(value) != value
    ):
        return fallback
    return value
