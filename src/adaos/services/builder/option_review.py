"""Read exact human-review facts from previously frozen semantic options.

This module is a display projection, not a compiler pass, model input, new
authority, or executor. It uses no application data/Preview reads.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from .semantic_graph import INSPECTION_SELECTION, MOMENT_ADVICE_COPY, MOMENT_MEMBER_ORDER, digest, operation_write_set
from .workflow import BuilderWorkflowError


SCHEMA = "adaos.pending_action.review_delta.v1"
_KINDS = {
    "label.set": "localized_text",
    MOMENT_ADVICE_COPY: "localized_text",
    INSPECTION_SELECTION: "initial_selection",
    "view.fields.reorder": "column_order",
    "view.scope.value.set": "filter_value",
    "command.guard.value.set": "guard_value",
    MOMENT_MEMBER_ORDER: "presentation_order",
}


def preserved_advice_placeholders(fact: Mapping[str, Any]) -> tuple[str, ...]:
    """Display names only from the typed, already admitted before/after pair."""
    from .semantic_activity import _PLACEHOLDER, message_placeholders_match

    language = fact.get("language")
    before, after = fact.get("before"), fact.get("after")
    if (fact.get("kind") != "localized_text" or language not in {"en", "ru"}
            or fact.get("property") != "advice." + language
            or not re.fullmatch(r"moment:[a-z][a-z0-9_-]{0,63}", str(fact.get("subject_ref", "")))
            or not isinstance(before, str) or not isinstance(after, str)):
        return ()
    names = list(dict.fromkeys(_PLACEHOLDER.findall(before)))
    parameters = [{"name": name} for name in names]
    if not message_placeholders_match({"before": before, "after": after}, parameters):
        return ()
    return tuple("{" + name + "}" for name in names)


def review_facts(operations: Sequence[Mapping[str, Any]], *, order_source=None) -> list[dict[str, Any]]:
    """One visible net delta per admitted property; never echo proposal prose."""
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    for write, op in zip(operation_write_set(operations), operations, strict=True):
        kind = _KINDS.get(write["kind"])
        if kind is None:
            raise BuilderWorkflowError("option review has no display contract for the operation")
        key = (write["ref"], write["property"])
        current = facts.get(key)
        if current is None:
            fact = {"kind": kind, "subject_ref": key[0], "property": key[1],
                    "before": write["before"], "after": write["after"]}
            if kind == "localized_text":
                fact["language"] = op["locale"]
            if kind == "presentation_order":
                from .activity_order_revision import exact_order_captions
                if order_source is None:
                    raise BuilderWorkflowError("order review needs the retained immutable captions")
                fact["captions"] = exact_order_captions(order_source, write["before"])
            facts[key] = fact
        else:
            if current["kind"] != kind or digest(current["after"]) != digest(write["before"]):
                raise BuilderWorkflowError("option review no longer has a continuous property trace")
            current["after"] = write["after"]
    return [fact for fact in facts.values() if digest(fact["before"]) != digest(fact["after"])]


def project_frozen_review(descriptor: Mapping[str, Any], requests: Mapping[str, Mapping[str, Any]], *,
                          order_source: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Expose known facts only when each bound request has the descriptor's identity."""
    source = {"revision": descriptor["source_revision"], "semantic_digest": descriptor["base_hash"]}
    alternatives = []
    for item in descriptor["options"]:
        request = requests[item["option_id"]]
        if (digest(request) != item["operation_digest"] or request["source_revision"] != source["revision"]
                or request["base_hash"] != source["semantic_digest"]):
            raise BuilderWorkflowError("review must be derived from the exact frozen option")
        alternatives.append({"choice_id": item["option_id"], "candidate_digest": item["semantic_digest"],
                             "effect_digest": item["operation_digest"],
                             "facts": review_facts(request["ops"], order_source=order_source)})
    return {"schema": SCHEMA, "source": source, "alternatives": alternatives}
