"""A single localized supplemental tip, with its typed data left in place."""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping

from .activity_order_revision import ActivityPresentationDerivation, require_exact_activity_brief
from .semantic_activity import message_placeholders_match
from .semantic_graph import MOMENT_ADVICE_COPY, digest, reduce_graph
from .semantic_label_requests import _QUOTED
from .task_spec import seal
from .workflow import BuilderWorkflowError


_COMMAND = r"(?:set the tip for|change the tip for|измени подсказку этапа|замени подсказку этапа)"
_LANGUAGES = {"in english": "en", "in russian": "ru", "на английском": "en", "на русском": "ru"}
_PREFIX = re.compile(rf"^{_COMMAND}\b", re.I)
_REQUEST = re.compile(rf"^{_COMMAND}\s+{_QUOTED}\s+({'|'.join(_LANGUAGES)})"
                      rf"(?:\s*:\s*|\s+(?:to|на)\s+){_QUOTED}\s*[.!]?$", re.I)
_SUGGEST = (r"(?:suggest (?:a (?:shorter|clearer|better) |a )?tip for|"
            r"предложи (?:(?:короткую|краткую|понятную|новую) )?подсказку (?:для этапа|этапа))")
_SUGGEST_PREFIX = re.compile(rf"^{_SUGGEST}\b", re.I)
_SUGGEST_REQUEST = re.compile(rf"^{_SUGGEST}\s+{_QUOTED}\s+({'|'.join(_LANGUAGES)})"
                              r"(?:\s*:\s*[^\r\n]+|\s*[.!]?)$", re.I)


def _literal(text, max_length=240):
    return (isinstance(text, str) and 0 < len(text) <= max_length and bool(text.strip())
            and len(text.splitlines()) == 1 and not any(ord(char) < 32 for char in text))


def parse_advice_request(instruction: str):
    statement = instruction.strip()
    if not _PREFIX.match(statement):
        return None
    match = _REQUEST.fullmatch(statement) if len(statement) <= 1000 else None
    if match is None:
        return {"kind": "clarification", "reason": "activity_advice_exact_request"}
    values = match.groups()
    moment = next(value for value in values[:4] if value is not None)
    text = next(value for value in values[5:] if value is not None)
    if not _literal(moment, 160) or not _literal(text):
        return {"kind": "clarification", "reason": "activity_advice_exact_request"}
    return {"kind": "moment_advice", "moment": moment, "locale": _LANGUAGES[values[4].casefold()], "text": text}


def parse_advice_suggestion(instruction: str):
    statement = instruction.strip()
    if not _SUGGEST_PREFIX.match(statement):
        return None
    match = _SUGGEST_REQUEST.fullmatch(statement) if len(statement) <= 1000 else None
    moment = next((value for value in match.groups()[:4] if value is not None), None) if match else None
    if not _literal(moment, 160):
        return {"kind": "advice_suggestion", "status": "clarification_required", "reason": "activity_advice_suggestion_scope"}
    return {"kind": "advice_suggestion", "status": "parsed", "moment": moment,
            "locale": _LANGUAGES[match[5].casefold()], "output_mode": "bounded_ops"}


def _moments(document):
    return ((document.get("layout") or {}).get("activity") or {}).get("moments") or []


def _moment(document, ref):
    matches = [item for item in _moments(document) if "moment:" + item["id"] == ref]
    if len(matches) != 1:
        raise BuilderWorkflowError("tip edit requires one existing activity moment")
    return matches[0]


def _translations(maybe_message):
    if not isinstance(maybe_message, Mapping):
        return {}
    return maybe_message["translations"] if maybe_message.get("kind") == "message" else maybe_message


def _named_moments(document, name):
    # Do not resolve a raw label template as if it were the label displayed
    # to this author. This bounded name route accepts exact static captions.
    return [row for row in _moments(document) if row["label"].get("kind") != "message"
            and name in {row["label"].get("en"), row["label"].get("ru")}]


def advice_value(moment, locale):
    advice = moment.get("advice")
    current = _translations(advice).get(locale)
    parameters = advice.get("parameters", []) if isinstance(advice, Mapping) else []
    if not _literal(current) or not message_placeholders_match({locale: current}, parameters):
        raise BuilderWorkflowError("tip edit requires existing short localized advice with its exact parameters")
    return current


def advice_scope_values(document, brief, ref, locale):
    require_exact_activity_brief(document, brief)
    moment = _moment(document, ref)
    return advice_value(moment, locale), [row["name"] for row in moment["advice"].get("parameters", [])]


def discover_advice_suggestion_scope(document, parsed):
    matches = _named_moments(document, parsed["moment"])
    if len(matches) != 1:
        return {"status": "clarification_required", "reason": "activity_advice_exact_moment"}
    [moment] = matches
    locale = parsed["locale"]
    try:
        advice_value(moment, locale)
    except BuilderWorkflowError:
        return {"status": "clarification_required", "reason": "activity_advice_unavailable"}
    ref = "moment:" + moment["id"]
    return {"status": "scoped", "write_refs": [ref], "write_properties": {ref: ["advice." + locale]},
            "advice_scope": {"ref": ref, "locale": locale}}

def update_advice(moment, operation):
    """Keep the absence flag, other locale, key, required guidance and data ports untouched."""
    locale, text = operation["locale"], operation["text"]
    before = advice_value(moment, locale)
    if before != operation["expected"]:
        raise BuilderWorkflowError("semantic advice precondition failed")
    advice = moment["advice"]
    if not _literal(text) or not message_placeholders_match({locale: text}, advice.get("parameters", [])):
        raise BuilderWorkflowError("a tip edit must retain exactly the existing typed parameters")
    _translations(advice)[locale] = text
    return before


def plan_advice_request(document, parsed):
    matches = _named_moments(document, parsed["moment"])
    if len(matches) != 1:
        return {"status": "clarification_required", "reason": "activity_advice_exact_moment", "candidates": []}
    [moment] = matches
    locale = parsed["locale"]
    try:
        before = advice_value(moment, locale)
    except BuilderWorkflowError:
        return {"status": "clarification_required", "reason": "activity_advice_unavailable", "candidates": []}
    if before == parsed["text"]:
        return {"status": "no_change", "reason": "activity_advice_already_matches", "candidates": []}
    ref = "moment:" + moment["id"]
    op = {"seq": 1, "kind": MOMENT_ADVICE_COPY, "ref": ref, "locale": locale,
          "expected": before, "text": parsed["text"]}
    try:
        update_advice(copy.deepcopy(moment), op)
    except BuilderWorkflowError:
        return {"status": "clarification_required", "reason": "activity_advice_parameters", "candidates": []}
    reduced = reduce_graph(document, [op], write_refs=[ref])
    return {"status": "planned", "ops": [op], "write_refs": [ref], "semantic_digest": reduced["semantic_digest"]}


def advice_descriptor(document, operation, *, visible_refs=()):
    ref, locale = operation["ref"], operation["locale"]
    moment = _moment(document, ref)
    names = _translations(moment["label"])
    prop = "advice." + locale
    advice = moment.get("advice") or {}
    dependencies = sorted({item["surface_ref"] for item in advice.get("parameters", [])} & set(visible_refs))
    # The descriptor is presentation-only; the compiler retains all existing
    # localized template/parameter source addresses from the immutable Brief.
    return {"ref": ref, "kind": "activity_moment", "label_en": names.get("en", ""), "label_ru": names.get("ru", ""),
            "supported_writes": [prop], "dependencies": dependencies,
            "dependencies_text": ", ".join(dependencies), "writes_text": prop}


def derive_advice_revision(document, brief, operation, *, reduced=None) -> ActivityPresentationDerivation:
    if operation.get("kind") != MOMENT_ADVICE_COPY or operation["expected"] == operation["text"]:
        raise BuilderWorkflowError("advice revision needs a changed exact supplemental locale")
    require_exact_activity_brief(document, brief)
    allowed = copy.deepcopy(document)
    update_advice(_moment(allowed, operation["ref"]), operation)
    result = reduced if reduced is not None else reduce_graph(document, [operation], write_refs=[operation["ref"]])
    if result["semantic_document"] != allowed:
        raise BuilderWorkflowError("tip edit must preserve all other semantic fields and owners")
    updated = copy.deepcopy(dict(brief))
    updated["interface_context"]["layout"] = copy.deepcopy(allowed["layout"])
    updated = seal(updated, id_key="brief_id", prefix="brief:")
    revised = {**allowed, "brief_ref": updated["brief_id"], "brief_digest": updated["digest"]}
    receipt = {"schema": "adaos.builder.prototype_activity_advice_derivation.v1",
               "moment_ref": operation["ref"], "property": "advice." + operation["locale"],
               "previous_text": operation["expected"], "next_text": operation["text"],
               "previous_brief_ref": brief["brief_id"], "previous_brief_digest": brief["digest"],
               "brief_ref": updated["brief_id"], "brief_digest": updated["digest"], "semantic_digest": digest(revised)}
    return ActivityPresentationDerivation(revised, updated, receipt)
