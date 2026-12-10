"""Close evidence references over declared, unambiguous ownership edges."""

import re
from collections.abc import Mapping
from .operation_contract import query_kind_for_operation

from .prototype_context import (
    prototype_process_constraints,
    prototype_state_requirements,
)


_CARDINAL_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_PRODUCT_VIEW_CARDINALITY = re.compile(
    r"\bexactly\s+(?P<count>\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"\s+(?:semantic\s+)?product\s+views?\b",
    re.IGNORECASE,
)
_AUTHORING_STATE_FALSE_POSITIVE = re.compile(
    r"^(?:build|create|implement|develop|design|make|produce|correct|preserve|replace)\b",
    re.IGNORECASE,
)


def _state_requirement_key(statement: object) -> str | None:
    key = " ".join(str(statement or "").casefold().split())
    if not key or _AUTHORING_STATE_FALSE_POSITIVE.match(key):
        return None
    return re.sub(r"\s+states?$", "", key).strip()


def _product_view_cardinalities(brief: Mapping) -> set[int]:
    counts: set[int] = set()
    for group in ("principal_jobs", "residual_requirements"):
        for item in brief.get(group) or []:
            statement = str(item.get("statement") or "")
            for match in _PRODUCT_VIEW_CARDINALITY.finditer(statement):
                raw = match.group("count").casefold()
                counts.add(int(raw) if raw.isdigit() else _CARDINAL_WORDS[raw])
    problem = brief.get("problem")
    if isinstance(problem, Mapping) and problem.get("state") == "known":
        for match in _PRODUCT_VIEW_CARDINALITY.finditer(
            str(problem.get("value") or "")
        ):
            raw = match.group("count").casefold()
            counts.add(int(raw) if raw.isdigit() else _CARDINAL_WORDS[raw])
    return counts


def close_bindings(document: dict, brief: Mapping | None) -> list[dict]:
    views = {f"view:{item['id']}": item for item in document["views"]}
    commands = {f"command:{item['id']}": item for item in document["commands"]}
    collections = {item["id"]: item for item in (brief or {}).get("collection_requirements", [])}
    operations = {item["id"]: item for item in (brief or {}).get("operations", [])}
    states = {f"state:{item['id']}": item for item in document.get("representative_states", [])}
    normalizations = []
    for binding in document["requirement_bindings"]:
        explicit = set(binding["semantic_refs"])
        refs = set(explicit)
        for ref in explicit:
            state = states.get(ref)
            if state is not None and f"view:{state.get('view_ref')}" in views:
                refs.add(f"view:{state['view_ref']}")
            if ref in commands:
                refs.add(f"view:{commands[ref]['view_ref']}")
        for ref in list(refs):
            if ref in views:
                refs.add(f"resource:{views[ref]['resource_ref']}")
        for ref in list(refs):
            if not ref.startswith("resource:"):
                continue
            owned = {key: view for key, view in views.items()
                     if f"resource:{view['resource_ref']}" == ref}
            roles = ["collection"] if binding["requirement_ref"] in collections else []
            if collections.get(binding["requirement_ref"], {}).get("interaction") == "capture_each":
                roles.append("editor")
            for role in roles:
                candidates = [key for key, view in owned.items() if view["role"] == role]
                if len(candidates) == 1:
                    refs.add(candidates[0])
        kind = operations.get(binding["requirement_ref"], {}).get("kind")
        query_kind = query_kind_for_operation(kind)
        if query_kind is not None:
            query_views = [views[ref] for ref in refs if ref in views]
            if not query_views:
                query_views = [view for view in views.values() if f"resource:{view['resource_ref']}" in refs]
            queries = [f"query:{query['id']}" for view in query_views
                       for query in view.get("query_controls", []) if query["kind"] == query_kind]
            if len(queries) == 1 or len(query_views) == 1:
                refs.update(queries)
        for ref in sorted(refs - explicit):
            normalizations.append({"kind": "binding_ownership", "from": binding["requirement_ref"], "to": ref})
        binding["semantic_refs"] = sorted(refs)
    return normalizations


def binding_findings(document: Mapping, brief: Mapping | None) -> list[dict]:
    if brief is None:
        return []
    views = {f"view:{view['id']}": view for view in document["views"]}
    bindings = {item["requirement_ref"]: set(item["semantic_refs"]) for item in document["requirement_bindings"]}
    gaps = {item["requirement_ref"] for item in document["capability_gaps"]}
    process_refs = {item["id"] for item in prototype_process_constraints(brief)}
    findings = []

    def add(ref, detail):
        findings.append({"code": "semantic.requirement_binding_incomplete", "path": "$.requirement_bindings",
                         "requirement_ref": ref, "detail": detail})

    cardinalities = _product_view_cardinalities(brief)
    if len(cardinalities) > 1:
        findings.append({
            "code": "semantic.product_view_cardinality_conflict",
            "path": "$.views",
            "expected_counts": sorted(cardinalities),
            "detail": (
                "Prototype Brief contains conflicting exact product-view counts: "
                f"{sorted(cardinalities)}"
            ),
        })
    elif cardinalities:
        expected = next(iter(cardinalities))
        actual = len(document.get("views") or [])
        if actual != expected:
            findings.append({
                "code": "semantic.product_view_count_mismatch",
                "path": "$.views",
                "expected_count": expected,
                "actual_count": actual,
                "semantic_refs": [
                    f"view:{item['id']}" for item in document.get("views") or []
                ],
                "detail": (
                    f"Prototype Brief requires exactly {expected} product views; "
                    f"semantic document declares {actual}"
                ),
            })

    used_state_refs: dict[str, tuple[str, str]] = {}
    # A reviewed functional surface already has its own checked fixture
    # proof. Requiring a CRUD representative_state even for such workspaces
    # makes the admitted surface-only grammar incapable of expressing a
    # genuine observed state. Only the explicitly selected typed state
    # families qualify here; prose summaries, arbitrary surfaces and owner
    # addresses cannot stand in for the state. The compiler independently
    # verifies every fixture/proof pair before lowering.
    from .semantic_surfaces import admitted_fixture_surface_refs
    selected_surfaces = admitted_fixture_surface_refs(brief)
    surface_state_refs = {
        f"surface:{surface['id']}" for surface in document.get("capability_surfaces", [])
        if surface.get("capability_ref") in selected_surfaces
        and surface.get("binding_mode") == "fixture"
        and (surface.get("proof") or {}).get("kind") in {
            "operation_observation", "inspection_selection", "preview_availability"}
    }
    for requirement in prototype_state_requirements(brief):
        ref = str(requirement.get("id") or "")
        requirement_key = _state_requirement_key(requirement.get("statement"))
        if not ref or ref in gaps or requirement_key is None:
            continue
        state_refs = sorted(
            item for item in bindings.get(ref, set()) if item.startswith("state:") or item in surface_state_refs
        )
        if len(state_refs) != 1:
            findings.append({
                "code": "semantic.representative_state_binding_required",
                "path": "$.requirement_bindings",
                "requirement_ref": ref,
                "semantic_refs": state_refs,
                "detail": (
                    f"representative-state requirement {ref!r} must bind exactly "
                    "one explicit state proof"
                ),
            })
            continue
        state_ref = state_refs[0]
        prior = used_state_refs.get(state_ref)
        if prior is not None and prior[1] != requirement_key:
            findings.append({
                "code": "semantic.representative_state_binding_reused",
                "path": "$.requirement_bindings",
                "requirement_ref": ref,
                "semantic_refs": [state_ref],
                "detail": (
                    f"representative-state requirements {prior[0]!r} and {ref!r} "
                    f"reuse {state_ref!r}; each accepted state needs independent proof"
                ),
            })
        elif prior is None:
            used_state_refs[state_ref] = (ref, requirement_key)

    for requirement in document.get("automation_requirements", []):
        ref = requirement["requirement_ref"]
        if not any(item.startswith(("view:", "state:")) for item in bindings.get(ref, set())):
            add(ref, f"automation requirement {ref!r} needs a visible prototype binding")

    for operation in brief.get("operations", []):
        ref, kind = operation["id"], operation["kind"]
        if ref in process_refs:
            continue
        query_kind = query_kind_for_operation(kind)
        if query_kind is None or ref in gaps:
            continue
        queries = {f"query:{query['id']}" for view in views.values()
                   for query in view.get("query_controls", []) if query["kind"] == query_kind}
        if not bindings.get(ref, set()) & queries:
            add(ref, f"{kind} requirement {ref!r} must bind a {kind} query control")
    for requirement in brief.get("collection_requirements", []):
        ref = requirement["id"]
        if ref in gaps:
            continue
        bound = bindings.get(ref, set())
        owned = [view for key, view in views.items() if key in bound and f"resource:{view['resource_ref']}" in bound]
        if not any(view["role"] == "collection" for view in owned):
            add(ref, f"collection requirement {ref!r} must bind a matching item resource and collection view")
        if requirement.get("interaction") == "capture_each" and not any(view["role"] == "editor" for view in owned):
            add(ref, f"capture_each requirement {ref!r} must bind a matching editor view")
    return findings
