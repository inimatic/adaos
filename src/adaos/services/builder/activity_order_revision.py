"""A reviewed presentation permutation can derive a Brief, not business scope."""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .semantic_graph import MOMENT_MEMBER_ORDER, digest, operation_property, reduce_graph
from .semantic_label_requests import _QUOTED
from .task_spec import seal, verify_identity
from .workflow import BuilderWorkflowError


_REQUEST = re.compile(
    rf"^(?:move panel|перемести панель)\s+{_QUOTED}\s+(?:before|перед)\s+{_QUOTED}"
    rf"\s+(?:in|в)\s+{_QUOTED}(?:\s+(in English|in Russian|на английском|на русском))?\s*[.!]?$", re.I
)
_PREFIX = re.compile(r"^(?:move panel|перемести панель)\b", re.I)
_REFINEMENT_PREFIX = re.compile(r"^(?:Order refinement|Уточнение порядка)[ \t]*:", re.I)
_REFINEMENT = re.compile(
    rf"^{_QUOTED}[ \t]+(?:before|перед)[ \t]+{_QUOTED}"
    r"(?:[ \t]+(in English|in Russian|на английском|на русском))?[.!]?$", re.I
)
_LANGUAGES = {"in english": "en", "in russian": "ru", "на английском": "en", "на русском": "ru"}
ORDER_ROLES = ("focal", "supporting")


def parse_order_request(instruction: str) -> dict[str, Any] | None:
    text = instruction.strip()
    if not _PREFIX.match(text):
        return None
    match = _REQUEST.fullmatch(text) if len(text) <= 1000 else None
    if match is None:
        return {"kind": "clarification", "reason": "exact_panel_and_activity_names_required"}
    values = [next(value for value in match.groups()[start:start + 4] if value is not None) for start in (0, 4, 8)]
    if any(not value.strip() or len(value) > 160 for value in values):
        return {"kind": "clarification", "reason": "exact_panel_and_activity_names_required"}
    return {"kind": "moment_order", "move": values[0], "before": values[1], "moment": values[2],
            "locale": _LANGUAGES.get((match[13] or "").casefold())}


def parse_order_refinement(instruction: str) -> dict[str, Any] | None:
    """An explicit reply in the current topic, not a way to address a new moment."""
    statement = instruction.strip()
    prefix = _REFINEMENT_PREFIX.match(statement)
    if prefix is None:
        return None
    body = statement[prefix.end():].strip()
    match = _REFINEMENT.fullmatch(body) if len(body) <= 400 and len(body.splitlines()) == 1 else None
    if match is None:
        return {"status": "clarification_required"}
    values = [next(value for value in match.groups()[start:start + 4] if value is not None) for start in (0, 4)]
    if any(not value.strip() or len(value) > 160 or any(ord(char) < 32 for char in value) for value in values):
        return {"status": "clarification_required"}
    return {"status": "exact_pair", "move": values[0], "before": values[1],
            "locale": _LANGUAGES.get((match[9] or "").casefold())}


def current_order(document: Mapping[str, Any], ref: str, role: str) -> list[str]:
    moments = ((document.get("layout") or {}).get("activity") or {}).get("moments") or []
    selected = [moment for moment in moments if "moment:" + moment["id"] == ref]
    if len(selected) != 1 or role not in ORDER_ROLES:
        raise BuilderWorkflowError("order review needs one exact existing focal or supporting moment role")
    return list(selected[0][role + "_refs"])


def _literal_title(value, locale):
    if not isinstance(value, Mapping) or not isinstance(text := value.get(locale), str) or not text.strip():
        return None
    return text if len(text) <= 160 and len(text.splitlines()) == 1 else None


def _member_titles(document):
    groups = ((document.get("layout") or {}).get("workspace") or {}).get("groups") or []
    return {f"{kind}:{item['id']}": item.get("title") for kind, members in (
        ("group", groups), ("surface", document.get("capability_surfaces") or []), ("view", document.get("views") or [])
    ) for item in members}


def exact_order_captions(document, refs):
    """Keep immutable stable refs and provide only their usable existing copy.

    An anonymous structural group has an important shape but no name to
    interpolate into a review. Never invent one or show a compiler identifier
    in its place in this named authoring lane.
    """
    titles = _member_titles(document)
    localized = {loc: {ref: _literal_title(titles.get(ref), loc) for ref in refs} for loc in ("en", "ru")}
    if any(None in values.values() or len(set(values.values())) != len(refs) for values in localized.values()):
        raise BuilderWorkflowError("every ordered panel must have a distinct existing name in both review languages")
    return localized


def order_descriptor(document, operation, *, visible_refs=()):
    role, ref = operation["role"], operation["ref"]
    order = current_order(document, ref, role)
    moment = next(item for item in document["layout"]["activity"]["moments"] if "moment:" + item["id"] == ref)
    dependencies = sorted(set(order) & set(visible_refs))
    return {"ref": ref, "kind": "activity_moment", "label_en": _literal_title(moment.get("label"), "en") or "",
            "label_ru": _literal_title(moment.get("label"), "ru") or "",
            "supported_writes": [role + "_refs"], "dependencies": dependencies,
            "dependencies_text": ", ".join(dependencies), "writes_text": role + "_refs"}


def plan_order_request(document, parsed):
    layout = document.get("layout") or {}
    moments = (layout.get("activity") or {}).get("moments") or []
    members = _member_titles(document)
    addresses = set()
    locales = (parsed["locale"],) if parsed["locale"] else ("en", "ru")
    for locale in locales:
        for moment in moments:
            if _literal_title(moment.get("label"), locale) != parsed["moment"]:
                continue
            for role in ORDER_ROLES:
                order = moment[role + "_refs"]
                moving = [ref for ref in order if _literal_title(members.get(ref), locale) == parsed["move"]]
                before = [ref for ref in order if _literal_title(members.get(ref), locale) == parsed["before"]]
                if moving and before:
                    addresses.update((moment["id"], role, child, anchor) for child in moving for anchor in before)
    if len(addresses) != 1:
        return {"status": "clarification_required", "reason": "panel_order_scope_unresolved", "candidates": []}
    moment, role, moving, before = addresses.pop()
    ref = "moment:" + moment
    order = current_order(document, ref, role)
    result = list(order)
    if moving != before:
        result.remove(moving)
        result.insert(result.index(before), moving)
    if result == order:
        return {"status": "no_change", "reason": "panel_order_already_matches", "candidates": []}
    try:
        exact_order_captions(document, order)
    except BuilderWorkflowError:
        return {"status": "clarification_required", "reason": "panel_order_names_unavailable", "candidates": []}
    op = {"seq": 1, "kind": MOMENT_MEMBER_ORDER, "ref": ref, "role": role, "expected": order, "member_refs": result}
    return {"status": "planned", "ops": [op], "write_refs": [ref],
            "semantic_digest": reduce_graph(document, [op], write_refs=[ref])["semantic_digest"]}


def plan_order_refinement(document, brief, target, parsed):
    """Move one existing named panel within the exact original reviewed role."""
    ref, role = target["ref"], target["role"]
    before, captions = reviewable_order(document, brief, ref, role)
    if before != target["before"]:
        raise BuilderWorkflowError("order refinement cannot use a different published sequence")
    locales = (parsed["locale"],) if parsed["locale"] else ("en", "ru")
    addresses = {(moving, anchor) for language in locales
                 for moving in before if captions[language][moving] == parsed["move"]
                 for anchor in before if captions[language][anchor] == parsed["before"]}
    if len(addresses) != 1:
        return {"status": "refinement_needs_exact_panels"}
    moving, anchor = addresses.pop()
    if moving == anchor:
        return {"status": "refinement_needs_exact_panels"}
    after = list(before)
    after.remove(moving)
    after.insert(after.index(anchor), moving)
    if after == before:
        return {"status": "no_change"}
    return {"status": "planned", "operation": {"seq": 1, "kind": MOMENT_MEMBER_ORDER, "ref": ref, "role": role,
                                                 "expected": before, "member_refs": after}}


def is_order_revision(ops) -> bool:
    return len(ops) == 1 and ops[0].get("kind") == MOMENT_MEMBER_ORDER


@dataclass(frozen=True, slots=True)
class ActivityPresentationDerivation:
    document: dict[str, Any]
    brief: dict[str, Any]
    layout_receipt: dict[str, Any]


def require_exact_activity_brief(document, brief):
    """A presentation edit derives only from the accepted immutable interface."""
    if not isinstance(brief, Mapping):
        raise BuilderWorkflowError("presentation edit needs the exact accepted interface Brief")
    try:
        verify_identity(brief, id_key="brief_id", prefix="brief:")
    except (ValueError, KeyError) as error:
        raise BuilderWorkflowError("presentation edit needs the exact accepted interface Brief") from error
    expected_layout = (brief.get("interface_context") or {}).get("layout")
    if (expected_layout != document.get("layout") or brief["brief_id"] != document.get("brief_ref")
            or brief["digest"] != document.get("brief_digest")):
        raise BuilderWorkflowError("presentation edit cannot replace a different or unapproved interface")


def reviewable_order(document, brief, ref, role):
    """Read one order from the exact published interface and its accepted Brief."""
    require_exact_activity_brief(document, brief)
    before = current_order(document, ref, role)
    if not 2 <= len(before) <= 12:
        raise BuilderWorkflowError("presentation order requires two to twelve existing members")
    return before, exact_order_captions(document, before)


def derive_order_revision(document, brief, operation, *, reduced=None) -> ActivityPresentationDerivation:
    """Dry derive under the old Brief. This function confers no adoption authority."""
    if operation.get("kind") != MOMENT_MEMBER_ORDER:
        raise BuilderWorkflowError("presentation order needs its exact same-role operation")
    before, captions = reviewable_order(document, brief, operation["ref"], operation["role"])
    after = operation["member_refs"]
    if before == after or before != operation["expected"]:
        raise BuilderWorkflowError("presentation order requires a changed, exact prior order")
    result = reduced if reduced is not None else reduce_graph(document, [operation], write_refs=[operation["ref"]])
    altered = result["semantic_document"]
    allowed = copy.deepcopy(document)
    moment = next(item for item in allowed["layout"]["activity"]["moments"] if "moment:" + item["id"] == operation["ref"])
    prop = operation_property(operation)
    moment[prop] = list(after)
    if len(before) != len(after) or set(before) != set(after) or altered != allowed:
        raise BuilderWorkflowError("presentation order must preserve all other semantic fields and owners")
    updated = copy.deepcopy(dict(brief))
    updated["interface_context"]["layout"] = copy.deepcopy(altered["layout"])
    updated = seal(updated, id_key="brief_id", prefix="brief:")
    revised = {**altered, "brief_ref": updated["brief_id"], "brief_digest": updated["digest"]}
    receipt = {"schema": "adaos.builder.prototype_activity_order_derivation.v1",
               "moment_ref": operation["ref"], "property": prop, "previous_order": before, "next_order": list(after),
               "previous_brief_ref": brief["brief_id"], "previous_brief_digest": brief["digest"],
               "brief_ref": updated["brief_id"], "brief_digest": updated["digest"],
               "semantic_digest": digest(revised), "captions": captions}
    return ActivityPresentationDerivation(revised, updated, receipt)
