"""Presentation latitude for a revision of an exact semantic Prototype."""

from __future__ import annotations

from collections.abc import Mapping

from adaos.services.builder_context import digest


REVISION_DESIGN_MODES = {
    "requirements": (
        "Keep the existing layout and navigation, including the region, section, source resource and activation "
        "of existing views. Implement the admitted requirements in that structure. Add views or evidence where "
        "the task needs them. Preserve the existing layout spelling if it already expresses the needed layout."
    ),
    "redesign": (
        "The author explicitly permits a different information hierarchy, navigation and placement of views for "
        "the same product task. Use either an ordinary layout or a real workspace with a group, mode switcher or "
        "compact peer set. Keep the person's decision, its evidence and its action together. For example, an "
        "editorial view can show a queue beside the selected article and its review decision. Keep essential "
        "actions reachable on compact screens."
    ),
}


def freeze_revision_design(mode, baseline):
    """Use the authored revision context, including its exact source and view identities."""
    if not isinstance(mode, str) or mode not in REVISION_DESIGN_MODES:
        raise ValueError("Unknown Prototype revision design mode")
    document = baseline.get("document") if isinstance(baseline, Mapping) else None
    if (not isinstance(document, Mapping) or baseline.get("schema") != "adaos.builder.semantic_compiler_view.v1"
            or not baseline.get("revision") or baseline.get("view_digest") != digest(document)
            or not baseline.get("digest")):
        raise ValueError("Revision design requires an exact semantic Prototype base")
    return {
        "schema": "adaos.builder.revision_design.v1",
        "mode": mode,
        "base_revision": baseline["revision"],
        "baseline_digest": digest(baseline),
        "source_digest": baseline["digest"],
        "guidance": REVISION_DESIGN_MODES[mode],
        "authority": (
            "This decision governs presentation. The admitted task governs requirements and effects. "
            "Retain existing record identity, field types, requiredness and exact stored choice values. "
            "Use a separate field for a newly admitted concept instead of changing an old field's domain. "
            "Report missing behavior using a typed capability gap."
        ),
    }


def revision_design_findings(scope, baseline, document):
    if scope != freeze_revision_design(scope["mode"], baseline):
        raise ValueError("Prototype revision design scope differs from its retained base")
    before = baseline["document"]
    from .prototype_additive_evolution import schema_findings

    findings = schema_findings(before, document)
    if scope["mode"] == "redesign":
        return findings

    def report(path, detail):
        findings.append({"code": "semantic.revision_design_scope_exceeded", "gate": "G8",
                         "owner": "candidate", "path": path, "detail": detail})

    if before["layout"] != document["layout"]:
        report("$.layout", "The requirements revision preserves the existing layout. A layout change needs redesign scope.")
    for collection in ("views", "capability_surfaces"):
        result = {row["id"]: row for row in document.get(collection, ())}
        for existing in before.get(collection, ()):
            identity = existing["id"]
            current = result.get(identity)
            if current is None or any(existing.get(key) != current.get(key) for key in (
                "role", "region_role", "resource_ref", "surface", "activation_source_view_ref", "capability_ref",
            )) or (existing.get("section") or {}).get("id") != (current.get("section") or {}).get("id"):
                report(f"$.{collection}.@{identity}", f"Preserve the placement and navigation of {identity!r} in a requirements revision.")
    return findings
