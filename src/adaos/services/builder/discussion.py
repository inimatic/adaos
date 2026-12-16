"""A reviewed conversational draft is part of the publisher's work plan.

Model interpretations are not approvals. Requirements retain the original user
message references; only a signed plan can consume them into an executable Change.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy

from jsonschema import Draft202012Validator


MAX_ITEMS = 24
MAX_SOURCES = 24
MAX_BYTES = 30 * 1024
STATES = ("proposed", "agreed", "deferred")


REQUIREMENT = {
    "title": {"type": "string", "minLength": 1, "maxLength": 240},
    "lane": {"type": "string", "enum": ["prototype", "automation"]},
    "acceptance_criteria": {"type": "array", "minItems": 1, "maxItems": 4,
                            "items": {"type": "string", "minLength": 1, "maxLength": 500}},
}
DELTA = {"type": "array", "maxItems": MAX_ITEMS, "items": {
    "type": "object", "additionalProperties": False,
    "properties": {**REQUIREMENT,
        "item_ref": {"type": ["string", "null"], "maxLength": 80},
        "state": {"type": "string", "enum": list(STATES)},
        "source_message_ids": {"type": "array", "minItems": 1, "maxItems": MAX_SOURCES,
                               "items": {"type": "string", "minLength": 1, "maxLength": 180}}},
    "required": ["item_ref", "state", "source_message_ids", *REQUIREMENT],
}}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def empty():
    return {"items": [], "source_message_ids": []}


def observation(draft):
    """The editable portion, not archived model reasoning or transcript."""
    return deepcopy(draft.get("discussion") or empty())


def validate_sources(packet):
    """Bounded, owner-read source messages, never model-supplied history."""
    if (not isinstance(packet, dict) or set(packet) != {"complete", "messages"}
            or type(packet["complete"]) is not bool or not isinstance(packet["messages"], list)
            or len(packet["messages"]) > MAX_SOURCES):
        raise ValueError("Invalid Builder discussion history")
    ids = set()
    for row in packet["messages"]:
        if (not isinstance(row, dict) or set(row) != {"id", "text"}
                or not isinstance(row["id"], str) or not 1 <= len(row["id"]) <= 180
                or not isinstance(row["text"], str) or len(row["text"]) > 4000
                or row["id"] in ids):
            raise ValueError("Invalid Builder discussion source")
        ids.add(row["id"])
    if len(json.dumps(packet, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError("Narrow the Builder discussion history; no source was silently omitted")
    return ids


def validate_observation(value):
    """Validate at the MCP boundary, including the personal-provider tool loop."""
    if (not isinstance(value, dict) or set(value) != {"revision", "items", "source_message_ids", "max_tokens", "sources", "source_id"}
            or type(value["revision"]) is not int or value["revision"] < 0
            or type(value["max_tokens"]) is not int or value["max_tokens"] < 0
            or not isinstance(value["source_id"], str) or not 1 <= len(value["source_id"]) <= 180
            or not isinstance(value["source_message_ids"], list) or len(value["source_message_ids"]) > 100
            or not all(isinstance(ref, str) and 1 <= len(ref) <= 180 for ref in value["source_message_ids"])):
        raise ValueError("Invalid Builder discussion observation")
    validate_sources(value["sources"])
    Draft202012Validator(DELTA).validate(value["items"])
    ids = [item["item_ref"] for item in value["items"]]
    if not all(ids) or len(ids) != len(set(ids)):
        raise ValueError("Discussion requirements need distinct stable references")
    if len(json.dumps(value, ensure_ascii=False).encode()) > 38 * 1024:
        raise ValueError("Review a smaller discussion draft before continuing")
    return deepcopy(value)


def normalize_delta(value):
    Draft202012Validator(DELTA).validate(value)
    return [{**entry, "title": entry["title"].strip(),
             "acceptance_criteria": list(dict.fromkeys(c.strip() for c in entry["acceptance_criteria"])),
             "source_message_ids": list(dict.fromkeys(entry["source_message_ids"]))} for entry in value]


def apply_delta(current, delta, *, source_id, authorized_sources):
    """Apply one turn atomically. Revisions cannot erase the provenance of an older item."""
    items = deepcopy(current["items"])
    seen = set()
    for entry in normalize_delta(delta):
        refs = entry["source_message_ids"]
        if not entry["title"] or not all(entry["acceptance_criteria"]) or not set(refs) <= authorized_sources:
            raise ValueError("A requirement must cite verified author messages in this topic")
        ref = entry["item_ref"]
        match = next((row for row in items if row["item_ref"] == ref), None) if ref else None
        if ref and not match:
            raise ValueError("A discussion requirement no longer belongs to this draft")
        if match is None:
            # Retry or paraphrase of the same exact requirement must not append a second card.
            match = next((row for row in items if row["lane"] == entry["lane"]
                          and row["title"].casefold() == entry["title"].casefold()), None)
        if match:
            ref = match["item_ref"]
            if source_id not in refs:
                # Historical import may reconstruct a missing item, but may not change a current one.
                if any(match[k] != entry[k] for k in (*REQUIREMENT, "state")):
                    raise ValueError("Revising a draft requires evidence from the current turn")
                continue
            refs = list(dict.fromkeys([*match["source_message_ids"], *refs]))
            if len(refs) > MAX_SOURCES:
                raise ValueError("The requirement has reached its provenance limit; review it in a new iteration")
            items[items.index(match)] = {**entry, "item_ref": ref, "source_message_ids": refs}
        else:
            ref = "discussion." + digest([refs[0], entry["title"], entry["lane"]])[:24]
            items.append({**entry, "item_ref": ref})
        if ref in seen:
            raise ValueError("One interpretation per discussion requirement and turn")
        seen.add(ref)
    if len(items) > MAX_ITEMS or len(json.dumps(items, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError("Review or defer a smaller iteration; all earlier requirements are retained")
    return {"items": items, "source_message_ids": list(dict.fromkeys([
        *current["source_message_ids"], *(ref for entry in delta for ref in entry["source_message_ids"]), source_id]))[-100:]}


def plan_requirements(items):
    """Only explicitly agreed items are selected by default; the author reviews all checks."""
    return [{key: item[key] for key in REQUIREMENT} for item in items if item["state"] == "agreed"]


def prototype_execution_brief(items, locale, *, create_first=False):
    """Derive the executable instruction, not another set of requirements."""
    if create_first:
        introduction = ("Создай первый интерактивный прототип по согласованным условиям. "
                        "Выбери компоновку по пользовательскому сценарию."
                        if locale == "ru" else
                        "Create the first interactive prototype against the approved checks. "
                        "Choose the layout based on the user workflow.")
    else:
        introduction = ("Доработай существующий прототип по утверждённым условиям. Сохрани остальное поведение."
                        if locale == "ru" else
                        "Revise the existing prototype against the approved checks. Preserve other behavior.")
    lines = [introduction]
    for item in items:
        if item["lane"] == "prototype":
            lines.extend([item["title"], *("- " + criterion for criterion in item["acceptance_criteria"])])
    return "\n".join(lines)


def _legacy_intake_summary(value):
    # Immutable Builder packages normalize and bound the instruction before
    # registering it. Compare that exact representation, not fuzzy text or
    # a requirement title shared by a different author turn.
    normalized = " ".join(value.split())
    if len(normalized) <= 4000:
        return normalized
    marker = (f" [Detailed source: {len(normalized)} characters; "
              "the complete instruction remains linked through its source message and structured Issues.]")
    return normalized[:4000 - len(marker)].rstrip() + marker


def is_reviewed_prototype_intake_replay(workflow, metadata):
    """Detect legacy intake of the exact, already admitted discussion brief.

    This is an idempotency rule, not a text classifier: the current Change,
    signed response reference, author turn and complete derivative must all
    match the retained planning event. A later request with new provenance
    still needs normal admission, even if its text happens to be identical.
    """
    change = workflow.get("change") or workflow.get("change_set") or {}
    change_id = change.get("change_id") or change.get("change_set_id")
    if not change_id or change_id not in (metadata.get("change_set_id"), metadata.get("supersedes_change_set_id")):
        return False
    if change.get("status") in {"published", "rejected", "superseded"}:
        return False
    sources = set(metadata.get("source_message_ids") or [])
    request = " ".join(str(metadata.get("request") or "").split())
    if len(sources) != 2 or not request:
        return False
    for event in reversed(workflow.get("history") or []):
        plan = event.get("metadata") or {}
        if event.get("action") != "plan_change_set" or plan.get("change_set_id") != change_id:
            continue
        response = plan.get("interaction_response_id")
        if (not plan.get("prototype_acceptance_required") or not response or response not in sources
                or not sources - {response} <= set(plan.get("source_message_ids") or [])):
            return False
        issues = plan.get("issues") or []
        return any(request == _legacy_intake_summary(prototype_execution_brief(issues, locale, create_first=create_first))
                   for locale in ("ru", "en") for create_first in (False, True))
    return False


def model_observation(snapshot, turn):
    packet = turn.get("discussion_context") or {"complete": False, "messages": []}
    # Already captured messages stay in the durable item's provenance. Do not
    # pay to reread the full transcript on each status request or edit.
    sources = {"complete": packet["complete"], "messages": [
        row for row in packet["messages"] if row["id"] not in snapshot["source_message_ids"]]}
    value = {**snapshot, "source_id": turn["source_message_id"], "sources": sources}
    while len(json.dumps(value, ensure_ascii=False).encode()) > 38 * 1024 and sources["messages"]:
        sources["messages"].pop(0)
        sources["complete"] = False
    return validate_observation(value)


def prepare_result(plans, turn, observed, result):
    """Save draft interpretations and bind a full plan to its exact draft revision."""
    delta = list(result.pop("scope_delta", []))
    start = next((p for p in result["proposals"] if p["binding"].get("workflow_command") == "start_automation"), None)
    if start:
        change = (start["binding"].get("change_ref") or "").removeprefix("change:")
        if budget := plans.conversation_execution_budget(turn["application_id"], change):
            result["execution_budget"] = budget
    proposal = next((p for p in result["proposals"] if p["binding"].get("command") == "builder.change.plan"), None)
    if proposal:
        # Old/simple models may propose requirements with no separate delta.
        # Never let their short output replace a populated agreed draft.
        existing = [(item["lane"], item["title"].casefold()) for item in [*observed["items"], *delta]]
        for item in proposal.get("requirements") or ():
            identity = (item["lane"], item["title"].casefold())
            if identity not in existing:
                delta.append({**item, "item_ref": None, "state": "agreed", "source_message_ids": [turn["source_message_id"]]})
                existing.append(identity)
    if not delta and not proposal:
        return result
    current = plans.record_discussion_turn(turn["application_id"], expected_revision=observed["revision"],
        actor=turn["user_ref"], source_id=turn["source_message_id"],
        source_packet=observed["sources"], delta=delta)
    if proposal:
        selected = [item for item in current["items"] if item["state"] == "agreed"]
        if not selected:
            raise ValueError("Agree on at least one verifiable requirement before planning")
        proposal["requirements"] = plan_requirements(selected)
        result["discussion_plan"] = {"revision": current["revision"], "item_refs": [item["item_ref"] for item in selected],
                                     "digest": digest(selected), "max_tokens": current["max_tokens"]}
    result["discussion_saved"] = {"revision": current["revision"], "items": len(current["items"])}
    return result
