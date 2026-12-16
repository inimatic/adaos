"""Use the author's exact replacement text, never an inferred instruction."""
from __future__ import annotations

import re


_REPLY = re.compile(r"^(?:Refinement|Уточнение)[ \t]*:", re.I)


def parse_copy_refinement(instruction: str) -> dict | None:
    """Reserve an explicit reply form without intercepting ordinary questions."""
    statement = instruction.strip()
    match = _REPLY.match(statement)
    if match is None:
        return None
    text = statement[match.end():].strip()
    if not text or len(text) > 240 or len(text.splitlines()) != 1 or any(ord(char) < 32 for char in text):
        return {"status": "clarification_required"}
    return {"status": "exact_text", "text": text}
