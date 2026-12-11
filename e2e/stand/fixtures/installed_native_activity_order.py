"""Verify an authored presentation order on the exact retained independent PM."""
from __future__ import annotations

import copy

from installed_native_evolution import InstalledNativeEvolution


class InstalledNativeActivityOrder(InstalledNativeEvolution):
    def __init__(self, base, source, scenario, workflow, projection):
        super().__init__(base, source, scenario, workflow, projection)
        self.before_change = self._change()
        self._inspection: dict = {}

    def _change(self):
        change = self.workflow.prototype_edit_context("scenario", self.scenario, include_intake=True)["change"]
        return {key: value for key, value in change.items() if key != "status"}

    def receipt(self):
        from adaos.services.builder.publication_edit_basis import canonical_document
        from adaos.services.builder.prototype_publications import PrototypePublications
        from adaos.services.builder.semantic_graph import SemanticGraphService

        result = super().receipt()
        owner = PrototypePublications(self.workflow.state_dir)
        old, new = (owner.load(ref) for ref in (self.initial_ref, result["publication_ref"]))
        before, after = (canonical_document(item) for item in (old, new))
        moment = next(row for row in after["layout"]["activity"]["moments"] if row["id"] == "review")
        # Compare the complete approved business Brief, including requirements,
        # facts, transitions and display declarations older than this order.
        def business(value):
            scope = copy.deepcopy(value)
            scope.pop("brief_id")
            scope.pop("digest")
            scope["interface_context"].pop("layout")
            return scope

        def unchanged_outside_order():
            spec = copy.deepcopy(before)
            spec["brief_ref"], spec["brief_digest"] = after["brief_ref"], after["brief_digest"]
            original_moment = next(row for row in spec["layout"]["activity"]["moments"] if row["id"] == moment["id"])
            original_moment["focal_refs"] = moment["focal_refs"]
            return spec == after

        inspection = None
        if result["publication_ref"] != self.initial_ref:
            if result["publication_ref"] not in self._inspection:
                observed = SemanticGraphService(self.workflow).inspect(project_ref=self.project_ref)
                self._inspection[result["publication_ref"]] = {
                    "status": observed["status"], "write_count": observed.get("write_count"),
                    "design_revision": (observed.get("transaction") or {}).get("design_revision"),
                }
            inspection = self._inspection[result["publication_ref"]]
        return {**result, "ordered_panels": moment["focal_refs"], "inspection": inspection,
                "brief_ref": new["brief"]["brief_id"], "brief_digest": new["brief"]["digest"],
                "original_brief_ref": old["brief"]["brief_id"], "same_business_brief": business(old["brief"]) == business(new["brief"]),
                "same_change_requirements": self._change() == self.before_change,
                "same_source_scope": old["seed"].get("source_scope") == new["seed"].get("source_scope"),
                "unchanged_outside_order": unchanged_outside_order(), "model_requests": self.model_attempts}
