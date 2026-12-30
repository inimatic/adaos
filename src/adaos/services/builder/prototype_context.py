"""Compact stage-specific model context for Builder Prototype work."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from .prototype_stage import PROTOTYPE_STAGE_CONTRACT
from adaos.services.builder_intent import process_constraint_kind


MODEL_CONTEXT_SCHEMA = "adaos.builder.prototype_model_context.v1"
SEMANTIC_COMPILER_VIEW_SCHEMA = "adaos.builder.semantic_compiler_view.v1"


def _known_value(value: Any) -> Any | None:
    if not isinstance(value, Mapping) or value.get("state") != "known":
        return None
    return copy.deepcopy(value.get("value"))


def _statements(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    return [
        {
            "id": str(item.get("id") or ""),
            "statement": str(item.get("statement") or ""),
        }
        for item in value
        if isinstance(item, Mapping)
        and str(item.get("id") or "").strip()
        and str(item.get("statement") or "").strip()
    ]


def prototype_state_requirements(brief: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return stable model-facing refs for accepted representative states."""

    jobs = _statements(brief.get("principal_jobs"))
    jobs_by_statement = {item["statement"]: item["id"] for item in jobs}
    raw_states = _known_value(brief.get("representative_states"))
    if not isinstance(raw_states, list):
        raw_states = [] if raw_states is None else [raw_states]

    requirements: list[dict[str, str]] = []
    for raw in raw_states:
        statement = str(raw or "").strip()
        if not statement:
            continue
        job_ref = jobs_by_statement.get(statement)
        if job_ref:
            requirements.append({"job_ref": job_ref})
            continue
        requirements.append(
            {
                "id": f"representative_state:{len(requirements) + 1:02d}",
                "statement": statement,
            }
        )
    return requirements


def _requirement_inventory(brief: Mapping[str, Any]) -> list[dict[str, str]]:
    inventory = [
        {**item, "kind": kind}
        for group, kind in (
            ("principal_jobs", "job"), ("residual_requirements", "residual"),
            ("operations", "operation"), ("information_requirements", "information"),
            ("collection_requirements", "collection"),
        )
        for item in _statements(brief.get(group))
    ]
    inventory.extend(
        {**item, "kind": "representative_state"}
        for item in prototype_state_requirements(brief) if item.get("id")
    )
    return inventory


def prototype_process_constraints(brief: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Retain non-widget obligations, including old content-addressed Briefs."""
    contract = brief.get("task_contract")
    if isinstance(contract, Mapping):
        from .semantic_quality import responsive_quality_obligations
        return [{"id": row["id"], "statement": row["statement"],
                 "verification_family":row['verification_family'],
                 "verification_owner": "independent_browser_runtime"
                    if row['kind']=='verification' and row['verification_family']!='policy' else "process_review"}
                for row in contract["requirements"] if row["status"] == "active" and row["kind"] in {"authoring", "policy", "verification"}] + responsive_quality_obligations(brief)
    return [{**item, "verification_owner": kind}
            for item in _requirement_inventory(brief)
            if (kind := process_constraint_kind(item["statement"]))]


def prototype_requirement_inventory(brief: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return every accepted reference required by the canonical compiler."""
    excluded = {item["id"] for item in prototype_process_constraints(brief)}
    return [
        item for item in _requirement_inventory(brief) if item["id"] not in excluded
    ]


def prototype_model_requirement_inventory(
    brief: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Return the minimal model-facing set of independent UI obligations."""
    inventory = prototype_requirement_inventory(brief)
    # Operation extraction intentionally retains a principal job with the same
    # evidence. Requiring both IDs made every action consume two model bindings
    # without adding proof. Prefer the typed operation; similarly prefer any
    # already-retained requirement over an identical residual clause.
    operation_statements = {
        _requirement_statement_key(item)
        for item in inventory
        if item["kind"] == "operation"
    }
    seen_statements: set[str] = set()
    seen_state_statements: set[str] = set()
    result: list[dict[str, str]] = []
    for item in inventory:
        statement_key = _requirement_statement_key(item)
        if item["kind"] == "job" and statement_key in operation_statements:
            continue
        if item["kind"] == "residual" and statement_key in seen_statements:
            continue
        # States require exactly one state proof. An identical residual clause
        # may cover several views/fields/states: these are different contracts.
        if item["kind"] == "representative_state" and statement_key in seen_state_statements:
            continue
        result.append(item)
        seen_statements.add(statement_key)
        if item["kind"] == "representative_state":
            seen_state_statements.add(statement_key)
    return result


def _requirement_statement_key(item: Mapping[str, Any]) -> str:
    key = " ".join(str(item.get("statement") or "").casefold().split())
    if item.get("kind") == "representative_state":
        # Intent revisions often say both ``success states`` and ``success``.
        # They are one state proof, not two independently materialized states.
        key = re.sub(r"\s+states?$", "", key).strip()
    return key


def prototype_requirement_aliases(
    brief: Mapping[str, Any],
) -> dict[str, list[str]]:
    """Map compact model refs to equivalent canonical requirement refs.

    The aliases are derived only from byte-independent normalized statement
    equality. Core can therefore restore complete canonical coverage without a
    model call or a semantic guess.
    """

    canonical = prototype_requirement_inventory(brief)
    model = prototype_model_requirement_inventory(brief)
    model_ids = {item["id"] for item in model}
    model_by_statement: dict[str, str] = {}
    for item in model:
        key = _requirement_statement_key(item)
        model_by_statement.setdefault(key, item["id"])
    aliases: dict[str, list[str]] = {}
    for item in canonical:
        if item["id"] in model_ids:
            continue
        key = _requirement_statement_key(item)
        source_ref = model_by_statement.get(key)
        if source_ref:
            aliases.setdefault(source_ref, []).append(item["id"])
    return aliases


def expand_prototype_requirement_aliases(
    candidate: Mapping[str, Any], brief: Mapping[str, Any]
) -> dict[str, Any]:
    """Restore equivalent canonical bindings omitted from the compact view."""

    result = copy.deepcopy(dict(candidate))
    aliases = prototype_requirement_aliases(brief)
    if not aliases:
        return result
    covered = {
        str(item.get("requirement_ref") or "")
        for group in ("requirement_bindings", "capability_gaps")
        for item in result.get(group) or []
        if isinstance(item, Mapping)
    }
    automation_refs = {
        str(item.get("requirement_ref") or "")
        for item in result.get("automation_requirements") or []
        if isinstance(item, Mapping)
    }
    for group in ("requirement_bindings", "capability_gaps"):
        values = result.get(group)
        if not isinstance(values, list):
            continue
        additions: list[dict[str, Any]] = []
        for item in values:
            if not isinstance(item, Mapping):
                continue
            source_ref = str(item.get("requirement_ref") or "")
            for alias_ref in aliases.get(source_ref, []):
                if alias_ref in covered:
                    continue
                # A deferred job still needs a visible binding.  A binding on
                # its exact-statement operation can supply that disclosure,
                # while an operation capability gap must not be copied onto the
                # same canonical job and conflict with its Automation contract.
                if group == "capability_gaps" and alias_ref in automation_refs:
                    continue
                alias = copy.deepcopy(dict(item))
                alias["requirement_ref"] = alias_ref
                additions.append(alias)
                covered.add(alias_ref)
        values.extend(additions)
    return result


def compile_semantic_revision_model_context(
    document: Mapping[str, Any],
    brief: Mapping[str, Any],
    *,
    source_ref: str,
    revision: Any,
) -> dict[str, Any]:
    """Build a digest-addressed revision view without duplicate proof aliases."""

    canonical = copy.deepcopy(dict(document))
    from .source_field_bindings import binding_context
    source_bindings = binding_context(canonical,brief)
    source_bytes = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    source_digest = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    model_refs = [
        item["id"] for item in prototype_model_requirement_inventory(brief)
    ]
    aliases = prototype_requirement_aliases(brief)
    alias_to_source = {
        alias: source for source, values in aliases.items() for alias in values
    }
    from .semantic_ui_constraints import KINDS as DISPLAY_KINDS
    display_refs={row['assertion_ref'] for row in (brief.get('task_contract') or {}).get('constraints',[])
        if row['kind'] in DISPLAY_KINDS and row.get('assertion_ref')}

    for group in ("requirement_bindings", "capability_gaps"):
        compact_values: list[dict[str, Any]] = []
        values = canonical.get(group)
        if not isinstance(values, list):
            continue
        by_ref = {
            str(item.get("requirement_ref") or ""): item
            for item in values
            if isinstance(item, Mapping)
        }
        for requirement_ref in model_refs:
            item = by_ref.get(requirement_ref)
            if item is None:
                item = next(
                    (
                        by_ref[alias]
                        for alias, source in alias_to_source.items()
                        if source == requirement_ref and alias in by_ref
                    ),
                    None,
                )
            if item is None:
                continue
            value = copy.deepcopy(dict(item))
            value["requirement_ref"] = requirement_ref
            compact_values.append(value)
        if group=='requirement_bindings':
            kept={row['requirement_ref'] for row in compact_values}
            compact_values += [copy.deepcopy(dict(by_ref[ref])) for ref in sorted(display_refs-kept) if ref in by_ref]
        canonical[group] = compact_values

    view_bytes = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    view_digest = "sha256:" + hashlib.sha256(view_bytes).hexdigest()
    return {
        "schema": SEMANTIC_COMPILER_VIEW_SCHEMA,
        "source_ref": source_ref,
        "digest": source_digest,
        "view_digest": view_digest,
        "registry_ref": f"{source_ref}#compiler-view@{view_digest}",
        "revision": revision,
        "document": canonical,
        **({'source_field_bindings':source_bindings,
            'source_field_bindings_digest':_context_binding_digest(source_bindings)} if source_bindings else {}),
        "coverage": {
            "canonical_count": len(prototype_requirement_inventory(brief)),
            "model_count": len(model_refs),
            "omitted_alias_count": sum(len(values) for values in aliases.values()),
        },
        "policy": (
            "This digest-addressed compiler view omits exact-statement proof aliases and Core-only source fact assertion bindings. "
            "It retains exact display assertion bindings as owner locators, not additional provider output obligations. "
            "Its source_field_bindings metadata retains existing field identities, not new expected values or output requirements. "
            "Return one complete updated candidate using every Brief "
            "required_references id; Core restores canonical aliases before "
            "validation. Preserve identities, layout and unrelated behavior."
        ),
    }


def _context_binding_digest(value):
    from adaos.services.builder_context import digest
    return digest(value)


def compile_prototype_model_context(brief: Mapping[str, Any], *, compact: bool = False) -> dict[str, Any]:
    """Remove persistence metadata and raw-statement duplication from a brief.

    The full content-addressed brief remains the source of truth. This slice is
    only the bounded generation-stage view supplied to a design model.
    """

    value = copy.deepcopy(dict(brief))
    if value.get("schema") != "adaos.builder.prototype_brief.v1":
        raise ValueError("Builder Prototype model context requires a Prototype Brief")
    if isinstance(value.get('task_contract'), Mapping):
        from .source_relations import contract_relation_findings
        from .task_interpretation import TaskInterpretationRejected
        findings, _ = contract_relation_findings(value['task_contract'])
        from .source_obligations import contract_obligation_findings
        findings += contract_obligation_findings(value['task_contract'],require_derived=True)
        if findings:
            raise TaskInterpretationRejected(findings)

    jobs = _statements(value.get("principal_jobs"))
    state_requirements = prototype_state_requirements(value)
    process_constraints = prototype_process_constraints(value)
    process_ids = {item["id"] for item in process_constraints}
    model_requirement_ids = {
        item["id"] for item in prototype_model_requirement_inventory(value)
    }
    jobs = [item for item in jobs if item["id"] not in process_ids]
    state_requirements = [
        item
        for item in state_requirements
        if item.get("id", item.get("job_ref")) not in process_ids
        and (item.get("job_ref") or item.get("id") in model_requirement_ids)
    ]

    facts = {
        name: fact
        for name in ("outcome", "actors", "entities")
        if (fact := _known_value(value.get(name))) is not None
    }
    boundaries = {
        str(name): fact
        for name, descriptor in dict(value.get("boundaries") or {}).items()
        if (fact := _known_value(descriptor)) is not None
    }
    constraints = {
        str(name): fact
        for name, descriptor in dict(value.get("constraints") or {}).items()
        if (fact := _known_value(descriptor)) is not None
    }
    operations = [
        {
            key: copy.deepcopy(item.get(key))
            for key in ("id", "kind", "statement", "source_clause", "target", "effect_scope", "authority")
        }
        for item in value.get("operations") or []
        if isinstance(item, Mapping) and item.get("id") not in process_ids
    ]
    for operation in operations:
        operation["related_job_refs"] = [
            item["id"] for item in jobs if item["statement"] == operation["statement"]
        ]
    information_requirements = [
        {
            key: copy.deepcopy(item.get(key))
            for key in ("id", "kind", "interaction", "statement")
        }
        for item in value.get("information_requirements") or []
        if isinstance(item, Mapping)
    ]
    collection_requirements = [
        {
            key: copy.deepcopy(item.get(key))
            for key in ("id", "kind", "interaction", "statement")
        }
        for item in value.get("collection_requirements") or []
        if isinstance(item, Mapping)
    ]
    residual_requirements = [item for item in _statements(value.get("residual_requirements"))
                             if item["id"] not in process_ids]
    interpretation = (
        value.get("interpretation")
        if isinstance(value.get("interpretation"), Mapping)
        else {}
    )
    context = {
        "schema": MODEL_CONTEXT_SCHEMA,
        "stage_contract": copy.deepcopy(PROTOTYPE_STAGE_CONTRACT),
        "brief_ref": str(value.get("brief_id") or ""),
        "brief_digest": str(value.get("digest") or ""),
        "required_references": prototype_model_requirement_inventory(value),
        "process_constraints": process_constraints,
        "process_constraint_policy": "These retain authoring, privacy, preservation or stage obligations and independently owned verification instructions, not requests for widgets. Respect each verification_owner and verification_family. Process policy needs source/process review; query, action and rendered-state verification exercises actual controls in independent browser/runtime acceptance, not surrogate fixture states. Do not bind process policy to UI or invent capability gaps. They are not automatically passed. automation_scope must remain in the later Automation task, not become executable Prototype logic.",
        "coverage_policy": "Every required_references id needs evidence or an explicit gap. With owner-local output, put its ref in fulfills of each actual implementing element; Core merges those claims into one binding. One requirement can involve several views/fields/commands without inventing a surrogate element. With legacy explicit output, use actual semantic refs. Related jobs and operations may share elements; neither requirement replaces the other.",
        "knowledge_policy": "facts are admitted knowledge; unknowns are not omissions in the request. Infer a suitable entity/view design from the original user request, but do not present design choices as user-confirmed facts or external authority.",
        "primary_jobs": jobs,
        "residual_requirements": residual_requirements,
        "operations": operations,
        "information_requirements": information_requirements,
        "collection_requirements": collection_requirements,
        "state_requirements": state_requirements,
        "facts": facts,
        "boundaries": boundaries,
        "constraints": constraints,
        "assumptions": _statements(value.get("assumptions")),
        "open_questions": _statements(value.get("open_questions")),
        "capability_gaps": _statements(value.get("capability_gaps")),
        "unknowns": sorted(
            {
                str(item)
                for item in interpretation.get("unresolved_fields") or []
                if str(item).strip()
            }
        ),
    }
    if isinstance(value.get("interface_context"), Mapping):
        context["interface_context"] = copy.deepcopy(
            dict(value["interface_context"])
        )
        from .activity_design_proposal import core_owns_candidate_layout
        if core_owns_candidate_layout(value):
            context["candidate_layout_policy"] = (
                "The exact admitted activity layout is bound by Core and omitted from the provider output schema. "
                "Do not emit layout or recopy/refine its captions, geometry or membership. Fill the exact planned "
                "functional surface IDs/ports and target existing activity/moment/group refs in evidence. "
                "This is an unreviewed Prototype design proposal, not human approval.")
            if value["interface_context"]["design_candidate"].get("required_guidance"):
                from .activity_required_notice import verify_required_guidance_contract
                verify_required_guidance_contract(value["interface_context"], value["task_contract"])
                context["candidate_layout_policy"] += (
                    " Here, design_candidate.required_guidance already addresses source-required visible text "
                    "in the initial activity body's essential guidance. When the evidence grammar allows it, "
                    "target the specified moment for those existing requirements. Do not copy the notice into "
                    "a surface title, parameter value, optional tip or an invented view. This is not a new data port.")
            if value["interface_context"]["design_candidate"].get("view_plan") is not None:
                context["candidate_layout_policy"] += (
                    " This is a resource-backed focus: preserve all and only the exact view_plan IDs, roles, inline/modal "
                    "placements, region_role=result and section=null. Use ordinary resources and exact admitted source facts, "
                    "requirements and commands. Commands (including source_transition_context) must target a planned editor; "
                    "do not derive an additional technical editor from a collection/details context. "
                    "The view plan is presentation only and does not add functional or Automation authority.")
                from .semantic_record_copy import record_copy_profile
                if record_copy_profile(value):
                    context["candidate_layout_policy"] += (
                        " For inline Details the new record_title slot is null unless contextual copy is useful. "
                        "When used, keep the generic localized view.title; record_title.translations are templates "
                        "with uniquely named {name} parameters referencing exact already visible same-resource short_text "
                        "field IDs (simple path-safe identifiers, not a record value or a new query). Do not duplicate a "
                        "sample record name in the template. The compiler resolves that exact selected record and owns the "
                        "localized unobserved fallback. A source_transition_context may specify presentation_label: keep "
                        "the exact source-locale command name, translate other admitted locales; source transition identity, "
                        "field/effect/precondition remain Core-owned. Null keeps the original source label.")
        from adaos.services.ui_component_contracts import component_context_for_workspace
        workspace_context = component_context_for_workspace(value)
        if workspace_context:
            context["component_family_context"] = workspace_context["pin"]
            if value["interface_context"].get("functional_only"):
                context["functional_only_policy"] = (
                    "This exact accepted profile consists of functional surfaces and local layout/state only. "
                    "Keep resources, views, commands, relationships and resource representative_states empty. "
                "Use the selected typed surface fixture/proof and group/mode references. "
                "For each representative_state requirement bind exactly one distinct selected surface "
                "with a checked operation_observation, inspection_selection or preview_availability proof; "
                "a Markdown summary or a history/metric alone is not a state proof. "
                "If no admitted typed proof represents the state, report an explicit capability gap; "
                    "no fabricated CRUD entities or owner effects.")
    task_contract = value.get("task_contract")
    if isinstance(task_contract, Mapping):
        context["task_acceptance"] = {key: copy.deepcopy(task_contract[key])
                                      for key in ("facts", "transitions", "constraints", "design_freedom")}
        context["task_contract_digest"] = "sha256:" + hashlib.sha256(
            json.dumps(task_contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        context["knowledge_policy"] = "Task acceptance literals come from source evidence. Preserve their exact values, effects and scope. Design choices are reversible proposals. The model cannot certify acceptance."
        from .task_realization import task_realization_context
        realization=task_realization_context(value)
        if realization:
            context['task_realization']=realization
    if not compact:
        return context
    # Statements appear once; typed annotations reference the same exact IDs.
    context["schema"] = "adaos.builder.prototype_model_context.v2"
    context["exclusions"] = _statements(value.get("exclusions"))
    context["exclusion_policy"] = "Explicit exclusions are not implementation requirements or Automation obligations. Do not add UI, gaps or deferred work for them."
    context.pop("stage_contract")
    context.pop("primary_jobs")
    context.pop("residual_requirements")
    for group in ("operations", "information_requirements", "collection_requirements"):
        for item in context[group]:
            item.pop("statement", None)
            item.pop("source_clause", None)
            if isinstance(item.get("target"), Mapping) and item["target"].get("state") == "unknown":
                item.pop("target")
            if item.get("authority") == "unknown":
                item.pop("authority")
            for key in list(item):
                if item[key] is None:
                    item.pop(key)
    context["coverage_policy"] = "Bind every required_references id or report an explicit gap. Shared semantic refs are valid; emit each requirement id once."
    return context


def task_output_locales(brief, baseline=None, *, preferred=()):
    """Close language requirements over ABI-localized baseline and reviewed design slots.

    Record JSON and incidental dictionary keys are not UI language declarations.
    A reviewed composition's exact labels must not be lost in native generation.
    """
    from .semantic_prototype import semantic_prototype_contract
    from .interface_locales import INTERFACE_LOCALES, default_interface_locales, locale_code, locale_set
    schema = semantic_prototype_contract(version='v2')
    existing = set()
    def visit(value, declaration):
        reference = declaration.get('$ref')
        if reference:
            if reference in {
                '#/$defs/localizedText', '#/$defs/workspaceText',
                '#/$defs/workspaceOperationDescription', '#/$defs/surfaceText',
            }:
                if isinstance(value, Mapping):
                    existing.update(code for code in INTERFACE_LOCALES if isinstance(value.get(code), str))
                return
            target = schema
            for part in reference.removeprefix('#/').split('/'):target = target[part]
            visit(value,target)
            return
        for branch in declaration.get('anyOf', []):visit(value,branch)
        if isinstance(value,Mapping):
            for key, child in value.items():
                if key in declaration.get('properties', {}):visit(child,declaration['properties'][key])
        elif isinstance(value,list) and isinstance(declaration.get('items'),Mapping):
            for child in value:visit(child,declaration['items'])
    visit(baseline or {},schema)
    reviewed_layout = (brief.get('interface_context') or {}).get('layout')
    if isinstance(reviewed_layout, Mapping):
        visit(reviewed_layout, schema['$defs']['layout'])
    contract = brief['task_contract']
    requested = {locale_code(code) for row in contract['constraints'] if row['kind']=='locale' for code in row.get('locale_codes', [])}
    if not requested and not existing:
        requested = set(locale_set(preferred) if preferred else default_interface_locales(contract['source']['locale']))
    selected = tuple(code for code in INTERFACE_LOCALES if code in requested | existing)
    if not selected:
        from .task_interpretation import TaskInterpretationRejected
        raise TaskInterpretationRejected([{'code':'task.output_locale_unavailable','gate':'G4',
            'owner':'capability_admission','detail':'No supported output language is admitted for this task'}])
    return selected


def prototype_output_locales(instruction: str, *, locale: str, existing: list[str] = (),
                            brief: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    """Choose authoring languages without making a translation request implicit."""
    from .interface_locales import INTERFACE_LOCALES, default_interface_locales, locale_code

    admitted = _known_value((brief or {}).get("constraints", {}).get("locale"))
    language = locale_code(admitted or locale) or "en"
    text = instruction.casefold()
    bilingual = bool(re.search(r"\b(?:en|english|английск\w*)\b", text)
                     and re.search(r"\b(?:ru|russian|русск\w*)\b", text))
    requested = {item for item in existing if item in INTERFACE_LOCALES}
    explicit = bool(re.search(r"\b(?:in (?:english|russian)|на (?:русском|английском))\b", text))
    if explicit:
        requested.add(language)
    if not requested:
        requested.update(default_interface_locales(language))
    if bilingual:
        requested.update(("en", "ru"))
    return tuple(item for item in INTERFACE_LOCALES if item in requested)


__all__ = [
    "MODEL_CONTEXT_SCHEMA",
    "SEMANTIC_COMPILER_VIEW_SCHEMA",
    "compile_prototype_model_context",
    "prototype_state_requirements",
    "prototype_requirement_inventory",
    "prototype_model_requirement_inventory",
    "prototype_requirement_aliases",
    "expand_prototype_requirement_aliases",
    "compile_semantic_revision_model_context",
    "prototype_process_constraints",
    "prototype_output_locales",
]
