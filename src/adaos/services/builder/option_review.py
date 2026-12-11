"""Read exact human-review facts from previously frozen semantic options.

This module is a display projection, not a compiler pass, model input, new
authority, or executor. It uses no application data/Preview reads.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .semantic_graph import INSPECTION_SELECTION, digest, operation_write_set
from .workflow import BuilderWorkflowError


SCHEMA = "adaos.pending_action.review_delta.v1"
_KINDS = {
    "label.set": "localized_text",
    INSPECTION_SELECTION: "initial_selection",
    "view.fields.reorder": "column_order",
    "view.scope.value.set": "filter_value",
    "command.guard.value.set": "guard_value",
}


def review_facts(operations: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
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
            facts[key] = fact
        else:
            if current["kind"] != kind or digest(current["after"]) != digest(write["before"]):
                raise BuilderWorkflowError("option review no longer has a continuous property trace")
            current["after"] = write["after"]
    return [fact for fact in facts.values() if digest(fact["before"]) != digest(fact["after"])]


def project_frozen_review(descriptor: Mapping[str, Any], requests: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Expose known facts only when each bound request has the descriptor's identity."""
    source = {"revision": descriptor["source_revision"], "semantic_digest": descriptor["base_hash"]}
    alternatives = []
    for item in descriptor["options"]:
        request = requests[item["option_id"]]
        if (digest(request) != item["operation_digest"] or request["source_revision"] != source["revision"]
                or request["base_hash"] != source["semantic_digest"]):
            raise BuilderWorkflowError("review must be derived from the exact frozen option")
        alternatives.append({"choice_id": item["option_id"], "candidate_digest": item["semantic_digest"],
                             "effect_digest": item["operation_digest"], "facts": review_facts(request["ops"])})
    return {"schema": SCHEMA, "source": source, "alternatives": alternatives}
