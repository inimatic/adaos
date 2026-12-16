"""Conservative discovery for a model-assisted edit of visible localized copy.

A human does not provide compiler refs. The resolver binds a named existing
label to exactly one permitted property or asks a question before inference.
This is not a general natural-language authorization or a semantic executor.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

from .semantic_label_requests import _QUOTED


_LANGUAGES = {"in english": "en", "in russian": "ru", "на английском": "en", "на русском": "ru"}
_KINDS = {
    "view": "view", "screen": "view", "вида": "view", "экрана": "view", "представления": "view",
    "section": "surface", "раздела": "surface", "field": "field", "column": "field",
    "поля": "field", "столбца": "field", "колонки": "field",
}
_INTENT = (r"(?:(?:please|пожалуйста,?)\s+)?(?:suggest|compare|предложи(?:те)?|сравни(?:те)?)"
           r"\s+(?:(?:a|an|two|some|два|несколько)\s+)?"
           r"(?:(?:shorter|clearer|better|more concise|alternative|new|короткое|коротких|понятное|новое|варианта|вариантов)\s+)?"
           r"(?:titles?|labels?|names?|назван(?:ие|ия|ий)|заголов(?:ок|ка|ков)|подпис(?:ь|и|ей))\b")
_PREFIX = re.compile(r"^" + _INTENT, re.I)
_REQUEST = re.compile(rf"^(?P<intent>{_INTENT})\s+(?:for|of|для)\s+(?:the\s+)?"
                      r"(?P<target>" + "|".join(_KINDS) + r")\s+(?:" + _QUOTED + r"|(?P<unquoted>[^\n\"«»“”']{1,240}?))" +
                      r"\s+(?P<language>in English|in Russian|на английском|на русском)\s*[.!?]?$", re.I)
_MULTI = re.compile(r"\b(?:compare|сравни(?:те)?|two|some|два|несколько|варианта|вариантов)\b", re.I)


def parse_copy_suggestion(instruction: str) -> dict | None:
    text = instruction.strip()
    if not _PREFIX.match(text):
        return None
    match = _REQUEST.fullmatch(text) if len(text) <= 1000 else None
    if match is None:
        return {"status": "clarification_required", "reason": "name_copy_target_and_language"}
    label = next(value for value in match.groups()[2:7] if value is not None).strip()
    if not label or len(label) > 240:
        return {"status": "clarification_required", "reason": "name_copy_target_and_language"}
    return {"status": "parsed", "label": label, "kind": _KINDS[match["target"].casefold()],
            "locale": _LANGUAGES[match["language"].casefold()],
            "output_mode": "option_set" if _MULTI.search(match["intent"]) else "bounded_ops"}


def discover_copy_scope(document: Mapping, parsed: Mapping) -> dict:
    from .semantic_inspector import semantic_refs

    matches = [row for row in semantic_refs(document) if row["kind"] == parsed["kind"]
               and parsed["label"] in (row["label_en"], row["label_ru"])]
    if not matches:
        return {"status": "clarification_required", "reason": "copy_target_not_found"}
    if len(matches) != 1:
        return {"status": "clarification_required", "reason": "copy_target_ambiguous"}
    name = "label" if parsed["kind"] == "field" else "title"
    prop = f"{name}.{parsed['locale']}"
    node = matches[0]
    if prop not in node["supported_writes"]:
        return {"status": "clarification_required", "reason": "copy_target_not_independently_editable"}
    return {"status": "scoped", "write_refs": [node["ref"]], "write_properties": {node["ref"]: [prop]}}
