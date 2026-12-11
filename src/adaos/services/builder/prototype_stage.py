"""Stage boundaries shared by Prototype generation and Automation handoff."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any


PROTOTYPE_STAGE_CONTRACT = {
    "stage": "prototype",
    "acceptance": "interactive_preview_not_production_readiness",
    "design_freedom": {
        "goal": "smallest useful working interpretation of the user's request, not an exhaustive application",
        "required": "explicit requested outcomes and constraints, plus the controls needed to make those outcomes work",
        "choices": "unspecified fields, layout, navigation and detail level are model design choices, not missing user requirements",
        "quality": "simplicity, richness and polish are non-blocking review dimensions unless explicitly requested or necessary for usability",
        "clarification": "ask about ambiguity that changes the primary outcome or authority; leave reversible design choices to a working first prototype and human review",
        "limits": "do not add screens or requirements to fill the output budget; do not omit explicit outcomes to minimize output",
        "copy": "Interface messages, captions and fixture parameter values are presentation, not functional requirements. Use explicit localized templates and existing data refs; defer only a reviewed business requirement, never the nouns inside a caption.",
    },
    "executable_now": [
        "collection browsing, selection and detail disclosure",
        "supported local CRUD, search, filters and field validation",
        "representative states with visible, revision-bound fixture evidence",
    ],
    "automation_requirements": {
        "scope": "business_rule or external_integration only",
        "required": [
            "exact Brief job or residual requirement_ref with a prototype binding",
            "visible state or interaction illustrating the intended outcome",
            "disclosure in the requested UI locales of what is simulated or not enforced",
            "testable acceptance condition for Automation, including failure behavior",
        ],
        "not_allowed": "deferring supported UI interactions or claiming simulated rules are enforced",
    },
    "capability_gaps": "missing platform capability preventing the required prototype; remains a blocker",
}


def automation_requirement_refs(brief: Mapping[str, Any]) -> set[str]:
    """Resolve deferral authority by admitted ownership, never an ID prefix.

    Typed interpretation currently projects non-operation UI obligations into
    legacy residual slots. That storage location cannot grant permission to
    defer their supported Prototype behavior to Automation.
    """
    eligible = {str(row['id']) for group in ('principal_jobs', 'residual_requirements')
                for row in brief.get(group) or []}
    contract = brief.get('task_contract') or {}
    prototype_kinds = {'ui', 'information', 'collection', 'data_state', 'authoring', 'policy', 'verification', 'exclusion'}
    local_operations = {'list', 'inspect', 'search', 'filter', 'sort', 'create', 'update', 'assign', 'transition', 'delete', 'archive'}
    for row in contract.get('requirements') or []:
        if (row.get('kind') in prototype_kinds
                or row.get('kind') == 'behavior' and row.get('operation') in local_operations):
            eligible.discard(str(row['id']))
    return eligible


def prototype_builder_metadata(webui: Mapping[str, Any]) -> dict[str, Any]:
    value: Any = webui
    for key in ("ui", "application", "desktop", "pageSchema", "meta", "builder"):
        if not isinstance(value, Mapping):
            return {}
        value = value.get(key)
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}


def empty_canvas_widget() -> dict[str, Any]:
    return {
        "id": "builder-empty-canvas", "type": "ui.form", "area": "main",
        "inputs": {"fields": [{
            "id": "builder-empty-canvas-message", "type": "staticContent", "title": "Empty prototype canvas",
            "content": "Describe the interface in Builder to create the first prototype revision.",
        }]},
    }


def is_initial_canvas(webui: Mapping[str, Any]) -> bool:
    """Recognize the shipped empty-canvas template, including retained pre-marker versions."""
    page = (((webui.get("ui") or {}).get("application") or {}).get("desktop") or {}).get("pageSchema") or {}
    widgets = page.get("widgets") or []
    if not widgets:
        return prototype_builder_metadata(webui).get("empty_canvas") is True
    return widgets == [empty_canvas_widget()]


def prototype_automation_requirements(webui: Mapping[str, Any]) -> list[dict[str, Any]]:
    builder = prototype_builder_metadata(webui)
    return copy.deepcopy(builder.get("automation_requirements") or [])


def prototype_cbs_intent(webui: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read the package-neutral CBS authoring intent pinned to this Prototype."""

    builder = prototype_builder_metadata(webui)
    value = builder.get("cbs_intent")
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else None


def prototype_record_evidence(acceptance: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Exclude locale evidence from provider scaffolding and data promotion."""
    return [copy.deepcopy(dict(item)) for item in acceptance.get("prototype_resources") or []
            if isinstance(item, Mapping) and item.get("resource_type") != "prototype.locale_dictionaries"]


def automation_acceptance_checks(acceptance: Mapping[str, Any]) -> list[str]:
    return [
        f"Implement and test {item['requirement_ref']}: {item['statement']}. "
        f"Acceptance: {item['acceptance']}. Prototype fixtures or disclosure alone do not pass."
        for item in acceptance.get("automation_requirements") or []
    ]


def automation_obligations(
    document: Mapping[str, Any], brief: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Preserve accepted requirements; the model cannot declare them implemented."""
    statements = {
        str(item.get("id")): str(item.get("statement") or "")
        for group in ("principal_jobs", "residual_requirements")
        for item in (brief or {}).get(group) or []
        if isinstance(item, Mapping)
    }
    bindings = {
        str(item["requirement_ref"]): copy.deepcopy(item["semantic_refs"])
        for item in document.get("requirement_bindings") or []
    }
    return [
        {
            **copy.deepcopy(dict(item)),
            "statement": statements.get(str(item["requirement_ref"]), str(item.get("statement") or "")),
            "prototype_refs": bindings.get(str(item["requirement_ref"]), []),
            "status": "pending_automation",
            "brief_ref": document.get("brief_ref"),
            "brief_digest": document.get("brief_digest"),
        }
        for item in document.get("automation_requirements") or []
    ]
