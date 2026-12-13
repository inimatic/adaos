"""The CW additive family must not invalidate previously compiled UI revisions."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.semantic_graph import SemanticGraphService, digest, verify_baseline
from adaos.services.builder.semantic_prototype import compile_semantic_prototype
from adaos.services.builder.workflow import BuilderWorkflowError, BuilderWorkflowService
from adaos.services.ui_component_contracts import (
    component_contract_findings, project_component_contract, project_workspace_component_contract,
    retained_collection_contract,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/composable_workspaces/legacy-resource.fixture.json"


def retained():
    return json.loads(FIXTURE.read_text(encoding="utf8"))


def metadata(ui):
    return ui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]


def test_exact_prior_profile_recompiles_frozen_resource_ui_without_rebasing():
    fixture = retained()
    assert retained_collection_contract(fixture["component_contract"])["version"] == "1.5.0"
    assert component_contract_findings(fixture["webui"]) == []
    result = verify_baseline(fixture["document"], fixture["webui"], project_ref=fixture["project_ref"])
    assert result["compiled"]["webui"] == fixture["webui"]
    assert result["compiled"]["locale_dictionaries"] == fixture["locale_dictionaries"]
    assert result["component_contract"] == fixture["component_contract"]
    # New authoring remains on the current profile; the retained declaration
    # is never selected globally or by a version string without the exact pin.
    current = compile_semantic_prototype(fixture["document"], project_ref=fixture["project_ref"])
    assert metadata(current["webui"])["component_contract"] == project_component_contract()["provenance"]
    assert current["semantic_document"] == fixture["document"]
    assert current["webui"] != fixture["webui"]


def test_tampered_or_mixed_retained_profile_fails_closed():
    fixture = retained()
    tampered = copy.deepcopy(fixture["webui"])
    metadata(tampered)["component_contract"]["source_digest"] = "sha256:" + "0" * 64
    assert "component.projection_snapshot_incompatible" in {
        row["code"] for row in component_contract_findings(tampered)}
    with pytest.raises(BuilderWorkflowError, match="baseline drift"):
        verify_baseline(fixture["document"], tampered, project_ref=fixture["project_ref"])
    mixed = copy.deepcopy(fixture["webui"])
    metadata(mixed)["workspace_component_contract"] = project_workspace_component_contract()["provenance"]
    assert "component.workspace_base_profile_incompatible" in {
        row["code"] for row in component_contract_findings(mixed)}


def test_old_managed_project_label_edit_retains_its_exact_compiler_profile(tmp_path):
    value = retained()
    object_id = value["project_ref"].split(":", 1)[1]
    skills = tmp_path / "skills"
    skills.mkdir()
    root = tmp_path / "scenarios" / object_id
    root.mkdir(parents=True)
    for name, data in {"semantic.webui.json": value["document"], "webui.json": value["webui"],
                       "scenario.json": {"id": object_id, "version": "0.1.0", "ui": {"manifest": "webui.json"}}}.items():
        (root / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    (root / "scenario.yaml").write_text(f"id: {object_id}\nversion: 0.1.0\n", encoding="utf8")
    (root / "ui_revisions").mkdir()
    (root / "ui_revisions/001.json").write_text("{}", encoding="utf8")
    (root / "ui_revisions/current.txt").write_text("001\n", encoding="utf8")
    for locale, labels in value["locale_dictionaries"].items():
        path = root / f"assets/i18n/{locale}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(labels, ensure_ascii=False), encoding="utf8")
    workflow = BuilderWorkflowService(skills, root.parent, state_dir=tmp_path / "state")
    workflow.transition("scenario", object_id, "plan_change_set", metadata={
        "change_set_id": "legacy-label", "request": "Rename the work list", "issues": [
            {"issue_id": "label", "title": "Rename", "lane": "prototype", "acceptance_criteria": ["Retain behavior"]}]})
    service = SemanticGraphService(workflow)
    view = value["document"]["views"][0]
    ref = "view:" + view["id"]
    result = service.apply({"schema": "adaos.builder.semantic_graph_change.v1", "project_ref": "scenario:" + object_id,
        "change_id": "legacy-label", "transaction_id": "legacy-label-1", "source_revision": "001",
        "base_hash": digest(value["document"]), "expected_generation": workflow.describe("scenario", object_id)["generation"],
        "write_refs": [ref], "ops": [{"seq": 1, "kind": "label.set", "ref": ref, "locale": "en",
                                    "expected": view["title"]["en"], "text": "Reviewed queue"}]})
    assert result["revision"] == "002"
    runtime = json.loads((root / "webui.json").read_text(encoding="utf8"))
    document = json.loads((root / "semantic.webui.json").read_text(encoding="utf8"))
    assert metadata(runtime)["component_contract"] == value["component_contract"]
    assert verify_baseline(document, runtime, project_ref=value["project_ref"])["component_contract"] == value["component_contract"]


def test_warning_is_a_typed_appearance_kind_not_an_owner_effect():
    schema = json.loads((ROOT / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf8"))
    validator = Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/actionButton"})
    assert validator.is_valid({"id": "reconcile", "label": "Review retained attempt", "kind": "warning"})
    assert not validator.is_valid({"id": "reconcile", "label": "Review retained attempt", "kind": "untyped"})
    shape = project_component_contract()["validation_index"]["ui.actions"]["input_shapes"]["buttons"]
    assert "warning" in shape["properties"]["kind"]["enum"]
