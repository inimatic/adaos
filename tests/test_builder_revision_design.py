"""The owner can widen presentation without authorizing data migration."""

import copy

import pytest

from adaos.services.builder.generation_profiles import profile_metadata
from adaos.services.builder.revision_design import freeze_revision_design, revision_design_findings
from adaos.services.builder_context import digest


def retained():
    document = {
        "layout": {"pattern": "flow"},
        "resources": [{"id": "tasks", "identity_field_refs": [], "fields": []}],
        "views": [{"id": "results", "role": "collection", "region_role": "primary", "resource_ref": "tasks",
                   "section": {"id": "work"}}],
        "capability_surfaces": [],
    }
    return {"schema": "adaos.builder.semantic_compiler_view.v1", "revision": "002",
            "digest": digest(document), "view_digest": digest(document), "document": document}


def test_requirements_revision_can_extend_the_view_within_its_exact_route():
    before = retained()
    candidate = copy.deepcopy(before["document"])
    candidate["views"][0]["title"] = {"ru": "Ждут решения"}
    candidate["views"].append({"id": "evidence", "role": "details", "region_role": "primary", "resource_ref": "tasks"})
    candidate["views"][0]["section"]["title"] = {"ru": "Приёмка"}
    assert not revision_design_findings(freeze_revision_design("requirements", before), before, candidate)


def test_a_redesign_can_move_existing_views_and_preserves_resource_identity():
    before = retained()
    candidate = copy.deepcopy(before["document"])
    candidate["layout"] = {"pattern": "workbench"}
    candidate["views"][0]["region_role"] = "queue"
    candidate["views"][0]["section"] = None
    bounded = freeze_revision_design("requirements", before)
    redesign = freeze_revision_design("redesign", before)
    assert [row["path"] for row in revision_design_findings(bounded, before, candidate)] == ["$.layout", "$.views.@results"]
    assert not revision_design_findings(redesign, before, candidate)
    candidate["resources"][0]["id"] = "new-tasks"
    for mode in (bounded, redesign):
        assert any(row["code"] == "semantic.prototype_data_schema_conflict"
                   for row in revision_design_findings(mode, before, candidate))


def test_revision_design_scope_cannot_be_reused_after_the_base_changes():
    before = retained()
    decision = freeze_revision_design("redesign", before)
    successor = {**before, "revision": "003"}
    with pytest.raises(ValueError, match="differs from its retained base"):
        revision_design_findings(decision, successor, successor["document"])
    with pytest.raises(ValueError, match="exact semantic Prototype base"):
        freeze_revision_design("requirements", {**before, "view_digest": "stale"})


@pytest.mark.parametrize(("profile", "mode"), [
    ("s2-inline-requirements-revision-v1", "requirements"),
    ("s2-inline-experience-redesign-v1", "redesign"),
])
def test_revision_modes_use_owner_bound_generation(profile, mode):
    config = profile_metadata(profile)
    assert config["builder_revision_design_mode"] == mode
    assert config["builder_generation_run_protocol"] == "v1"
    assert "builder_revision_design_mode" not in profile_metadata("default")
