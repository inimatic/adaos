"""Prove required source literals in the initial activity body's essential guidance.

Only the explicit activity-design admission issues these addresses. Optional
advice, navigation captions, other moments and template values are not proof.
"""
from __future__ import annotations

from collections.abc import Mapping

from .source_obligations import display_evidence_locale, display_literal_matches, inventory


def _initial_moment(activity):
    moments = activity.get("moments") or []
    observation = activity.get("observation")
    if activity.get("kind") == "focus" and observation is None and len(moments) == 1:
        moment = moments[0]
    elif activity.get("kind") == "journey" and isinstance(observation, Mapping):
        target = observation.get("initial_inspected_ref")
        selected = [row for row in moments if row["id"] == target]
        eligibility = [row.get("eligible") for row in observation.get("states", []) if row["moment_ref"] == target]
        if len(selected) != 1 or eligibility != [True]:
            return None
        [moment] = selected
    else:
        return None
    return moment if moment.get("focal_refs") else None


def _notices(source):
    return [atom for atom in inventory(source["statement"], source["digest"])["atoms"]
            if atom["kind"] == "visible_text"]


def _unscoped(atom, source):
    # A model's empty subject is not proof that the person didn't name a
    # screen, audience or time. This lane accepts a complete bare directive.
    from .source_literals import _parts

    statement = source["statement"]
    for start, end in _parts(statement, ".!?\n"):
        if start <= atom["start"] < atom["end"] <= end:
            prefix = statement[start:atom["start"]].strip(" ,\t\r\n").casefold()
            return prefix in {"", "please", "could you", "пожалуйста"} and not statement[atom["end"]:end].strip()
    return False


def _covers(constraint, atom, source):
    return (constraint.get("kind") == "visible_text" and constraint.get("subject") == ""
            and (constraint.get("source_digest") or source["digest"]) == source["digest"]
            and set(atom["clause_ids"]) <= set(constraint["clause_ids"])
            and set(atom["values"]) <= set(constraint["values"]))


def _proves(moment, atom, locale):
    from .semantic_activity import message_literal_segments

    guidance = moment.get("guidance") if moment is not None else None
    if not isinstance(guidance, Mapping):
        return False
    parameterized = guidance.get("kind") == "message"
    text = (guidance["translations"] if parameterized else guidance).get(locale)
    if not isinstance(text, str):
        return False
    authored = message_literal_segments(text) if parameterized else [text]
    return all(display_literal_matches(literal, authored) for literal in atom["values"])


def plan_required_guidance(context, contract):
    """Use only positive, unscoped claims already grounded by source admission."""
    source = contract["source"]
    locale = display_evidence_locale(contract)
    activity = context["layout"]["activity"]
    moment = _initial_moment(activity)
    reports = []
    for atom in _notices(source):
        if not any(_covers(row, atom, source) for row in contract["constraints"]):
            continue
        if not _unscoped(atom, source):
            raise ValueError("An empty notice target cannot discard the display scope in the source. "
                             "This initial-moment proof only supports a standalone, unscoped notice.")
        if locale not in {"en", "ru"} or not _proves(moment, atom, locale):
            raise ValueError("An explicitly required unscoped notice must appear in the initial moment's essential guidance "
                             "in the required language, as literal copy outside any variable.")
        reports.append({"source_ref": atom["source_expectation_ref"], "locale": locale,
                        "moment_ref": "moment:" + moment["id"]})
    return reports


def verify_required_guidance(context, source):
    """Re-observe planned anchors, not mere presence of a design receipt."""
    design = context.get("design_candidate") or {}
    rows = design.get("required_guidance") or []
    if not rows:
        return []
    if (context.get("authority") != "admitted_prototype_design" or context.get("functional_only") is not True
            or design.get("candidate_layout_mode") != "core_owned_v1"):
        raise ValueError("Required activity guidance needs the admitted observation design")
    refs = [row["source_ref"] for row in rows]
    selected = [atom for atom in _notices(source) if atom["source_expectation_ref"] in refs and _unscoped(atom, source)]
    moment = _initial_moment(context["layout"]["activity"])
    if len(set(refs)) != len(rows) or [a["source_expectation_ref"] for a in selected] != refs:
        raise ValueError("Required activity guidance has no exact source notice")
    for atom, row in zip(selected, rows, strict=True):
        if (row["locale"] not in {"en", "ru"} or not _proves(moment, atom, row["locale"])
                or row["moment_ref"] != "moment:" + moment["id"]):
            raise ValueError("Required activity guidance does not match the admitted initial moment and locale")
    return selected


def observed_required_guidance(document, brief, contract):
    """Check the actual canonical slot as well as the earlier frozen plan."""
    context = brief.get("interface_context") or {}
    try:
        atoms = verify_required_guidance(context, contract["source"])
        if atoms:
            verify_required_guidance_contract(context, contract)
    except (ValueError, KeyError, TypeError):
        return []
    if not atoms:
        return []
    planned = _initial_moment(context["layout"]["activity"])
    observed = _initial_moment((document.get("layout") or {}).get("activity") or {})
    if (observed is None or observed["id"] != planned["id"] or observed.get("guidance") != planned.get("guidance")):
        return []
    return atoms


def verify_required_guidance_contract(context, contract):
    rows = (context.get("design_candidate") or {}).get("required_guidance") or []
    if rows and rows != plan_required_guidance(context, contract):
        raise ValueError("Required activity guidance does not match the admitted notice scopes and language")


def covers_required_notice(constraint, value, atoms, source):
    return any(value in atom["values"] and _covers(constraint, atom, source) for atom in atoms)


def required_notice_evidence_targets(context, contract, atoms):
    """Only a pre-existing, pure notice requirement must address this moment.

    Do not turn a generic task clause, corroborating source fact, or optional
    copy into a new requirement or prescribe its unrelated evidence targets.
    """
    from .task_spec import source_clauses

    source = contract["source"]
    clauses = {row["id"]: row["text"].strip() for row in source_clauses(source["statement"])}
    anchors = {row["source_ref"]: row["moment_ref"] for row in context["design_candidate"]["required_guidance"]}
    by_clause = {tuple(atom["clause_ids"]): anchors[atom["source_expectation_ref"]] for atom in atoms}
    for requirement in contract["requirements"]:
        cited = tuple(requirement["clause_ids"])
        if (cited in by_clause and len(cited) == 1 and requirement.get("status") == "active"
                and requirement.get("source_digest") == source["digest"] and requirement.get("kind") == "ui"
                and requirement.get("operation") is None and requirement["statement"].strip() == clauses.get(cited[0])):
            yield requirement, by_clause[cited]
