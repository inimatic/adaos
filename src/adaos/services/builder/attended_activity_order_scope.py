"""Discover one authored presentation role from an ordinary human request."""
from __future__ import annotations

import re
from collections.abc import Mapping

from .activity_order_revision import current_order, exact_order_captions
from .semantic_label_requests import _QUOTED
from .workflow import BuilderWorkflowError


_PREFIX = re.compile(r"^(?:suggest\s+(?:(?:an?|the)\s+)?(?:better\s+)?order\b|предложи(?:те)?\s+порядок\b)", re.I)
_REQUESTS = (
    re.compile(rf"^suggest\s+(?:(?:an?|the)\s+)?(?:better\s+)?order\s+for\s+(?:the\s+)?"
               rf"(primary|supporting)\s+panels\s+in\s+{_QUOTED}(?:\s*:\s*[^\r\n]{{1,400}})?\s*[.!?]?$", re.I),
    re.compile(rf"^предложи(?:те)?\s+порядок\s+(основных|дополнительных)\s+панелей\s+в\s+"
               rf"{_QUOTED}(?:\s*:\s*[^\r\n]{{1,400}})?\s*[.!?]?$", re.I),
)
_ROLES = {"primary": "focal", "supporting": "supporting", "основных": "focal", "дополнительных": "supporting"}


def parse_order_suggestion(instruction: str) -> dict | None:
    text = instruction.strip()
    if not _PREFIX.match(text):
        return None
    if len(text) <= 1000:
        for pattern in _REQUESTS:
            if match := pattern.fullmatch(text):
                title = next(value for value in match.groups()[1:] if value is not None)
                if 0 < len(title.strip()) <= 160 and len(title.splitlines()) == 1:
                    return {"status": "parsed", "kind": "order_suggestion", "title": title,
                            "role": _ROLES[match[1].casefold()], "output_mode": "bounded_ops"}
    return {"status": "clarification_required", "kind": "order_suggestion", "reason": "activity_order_suggestion_scope"}


def discover_order_suggestion_scope(document: Mapping, parsed: Mapping) -> dict:
    """Keep the original members and their known names in a single stable role."""
    activity = ((document.get("layout") or {}).get("activity") or {})
    matches = [
        moment for moment in activity.get("moments", [])
        if parsed["title"] in [(moment.get("label") or {}).get(code) for code in ("en", "ru")]
    ]
    if len(matches) != 1:
        return {"status": "clarification_required", "reason": "activity_order_suggestion_scope"}
    ref, role = "moment:" + matches[0]["id"], parsed["role"]
    before = current_order(document, ref, role)
    if len(before) < 2:
        return {"status": "clarification_required", "reason": "activity_order_suggestion_too_few"}
    try:
        exact_order_captions(document, before)
    except BuilderWorkflowError:
        return {"status": "clarification_required", "reason": "activity_order_names_unavailable"}
    return {"status": "scoped", "write_refs": [ref], "write_properties": {ref: [role + "_refs"]},
            "order_scope": {"ref": ref, "role": role}}
