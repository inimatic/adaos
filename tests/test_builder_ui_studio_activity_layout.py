"""UI Studio may explore a proportion, not reinterpret admitted activity work."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from adaos.apps.api import builder as builder_api
from adaos.apps.api.auth import require_token
from adaos.e2e.activity_experience_conformance import advisory_activity_reference
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
from adaos.services.builder.ui_studio import BuilderUIStudioError, BuilderUIStudioService
from adaos.services.builder.workflow import BuilderWorkflowService


ROOT = Path(__file__).resolve().parents[1]


def owned_reference(tmp_path, name):
    scenario = "studio-" + name
    project = "scenario:" + scenario
    source = tmp_path / "scenarios" / scenario
    (source / "ui_revisions").mkdir(parents=True)
    (source / "scenario.yaml").write_text(f"id: {scenario}\nversion: 0.1.0\n", encoding="utf-8")
    (source / "ui_revisions/001.json").write_text("{}", encoding="utf-8")
    (source / "ui_revisions/current.txt").write_text("001\n", encoding="utf-8")
    candidate, brief, proof = advisory_activity_reference(ROOT, name)
    seed = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=project)
    (source / "webui.json").write_text(json.dumps(seed["webui"]), encoding="utf-8")
    workflow = BuilderWorkflowService(tmp_path / "skills", source.parent, state_dir=tmp_path / "state")
    planned = workflow.transition("scenario", scenario, "plan_change_set", metadata={
        "change_set_id": "CH-proportions", "request": "Review the layout proportions on synthetic data.",
        "issues": [{"issue_id": "layout", "title": "Layout", "lane": "prototype", "acceptance_criteria": ["Keep the exact design."]}],
    })["workflow"]
    store = PrototypePublications(workflow.state_dir)

    def publish(revision, base, expected_generation, previous=None):
        prepared = store.prepare(seed["semantic_document"], brief=brief, project_ref=project, change_id="CH-proportions",
                                 revision=revision, base_revision=base, previous_publication_ref=previous)
        ref = prepared["publication_ref"]
        store.materialize(ref)
        assert workflow.commit_prepared_prototype("scenario", scenario, ref, expected_generation=expected_generation)["committed"]
        return prepared

    head = publish("002", "001", planned["generation"])

    def no_provider(**_):
        pytest.fail("Activity proportions must not request model inference")

    studio = BuilderUIStudioService(state_dir=workflow.state_dir, dev_scenarios_root=source.parent,
                                   workflow=workflow, submit=no_provider, wait=no_provider)
    return studio, workflow, source, head, proof, publish


@pytest.mark.parametrize("name,kind", [("builder", "journey"), ("pm", "focus")])
def test_current_semantic_roles_derive_detached_alternatives_and_preserve_every_other_payload(tmp_path, name, kind):
    studio, workflow, source, head, proof, _ = owned_reference(tmp_path, name)
    project = head["seed"]["project_ref"]
    offer = studio.activity_layout_offer(project)
    schema = json.loads((ROOT / "src/adaos/abi/builder.ui_studio_activity_layout_offer.v1.schema.json").read_text("utf-8"))
    Draft202012Validator(schema).validate(offer)
    assert offer["address"] == {"project_ref": project, "publication_ref": head["publication_ref"], "revision": "002",
                                "semantic_digest": head["compiled"]["semantic_digest"], "webui_digest": head["webui_digest"]}
    assert offer["meaning"]["kind"] == kind and offer["meaning"]["moment_ref"] == "moment:" + proof["moment"]
    assert offer["meaning"]["companion_ref"] == "surface:" + proof["companion"]
    assert offer["realization"]["primary_widget_id"] == proof["heading"]
    assert offer["realization"]["option_ids"] == ["result", "dialogue"]
    assert not list(studio.root.glob("experiments"))
    before_source = (source / "webui.json").read_bytes()
    before_state = workflow.lifecycle_state("scenario", source.name)
    experiment = studio.create_activity_layout_experiment(offer["address"])
    experiment_id = experiment["experiment_id"]
    assert experiment["activity_layout_source_ref"] == head["publication_ref"]
    assert all(row["evaluation"]["passed"] for row in experiment["options"])

    for option, delta in [("result", -60), ("dialogue", 120)]:
        base = copy.deepcopy(head["compiled"]["webui"])
        layout = base["ui"]["application"]["desktop"]["pageSchema"]["layout"]
        for variant in (layout, *layout.get("variants", [])):
            regions = {row["id"]: row for row in variant["regions"]}
            if {"result", proof["companion_region"]} <= regions.keys():
                size = regions[proof["companion_region"]]["size"]
                size["preferredPx"] = max(size["minPx"], min(size["maxPx"], size["preferredPx"] + delta))
        staged = studio.stage(experiment_id, option)
        assert staged["current_pointer_unchanged"] and staged["current_revision"] == "002"
        retained = studio.read_staged_revision(source.name, staged["revision"])
        assert retained["after_webui"] == base == studio.candidate(experiment_id, option)
        assert retained["locale_dictionaries"] == head["compiled"]["locale_dictionaries"]

    assert (source / "webui.json").read_bytes() == before_source
    assert (source / "ui_revisions/current.txt").read_text("utf-8").strip() == "001"
    assert workflow.lifecycle_state("scenario", source.name) == before_state
    assert workflow._committed_prototype_publication("scenario", source.name) == head
    with pytest.raises(BuilderUIStudioError, match="semantic layout"):
        studio.approve_projection(experiment_id, "cards")
    with pytest.raises(BuilderUIStudioError, match="exact source-bound"):
        studio.create_experiment(experiment["intent"])


def test_api_keeps_typed_offer_and_staged_experiments_bound_to_exact_current_publication(tmp_path):
    studio, workflow, source, head, _, publish = owned_reference(tmp_path, "pm")
    app = FastAPI()
    app.include_router(builder_api.router)
    app.dependency_overrides[require_token] = lambda: None
    app.dependency_overrides[builder_api._get_ui_studio_service] = lambda: studio
    client = TestClient(app)
    endpoint = "/ui-studio/activity-layout"
    query = {"object_type": "scenario", "object_id": source.name}
    offer = client.get(endpoint, params=query).json()["offer"]
    address = offer["address"]
    create = endpoint + "/experiments"
    assert client.post(create, json={**address, "by_widget": "invented"}).status_code == 422
    assert client.post(create, json={**address, "semantic_digest": "sha256:" + "1" * 64}).status_code == 409
    response = client.post(create, json=address)
    assert response.status_code == 200 and response.json()["model_calls"] == 0
    experiment_id = response.json()["experiment"]["experiment_id"]
    staged = studio.stage(experiment_id, "result")
    before = workflow.describe("scenario", source.name)
    new = publish("003", "002", before["generation"], previous=head["publication_ref"])
    assert client.get(endpoint, params=query).json()["offer"]["address"]["publication_ref"] == new["publication_ref"]
    assert client.post(create, json=address).status_code == 409
    with pytest.raises(BuilderUIStudioError, match="source changed"):
        studio.stage(experiment_id, "dialogue")
    with pytest.raises(BuilderUIStudioError, match="source changed"):
        studio.read_staged_revision(source.name, staged["revision"])


def test_legacy_webui_without_committed_source_never_gets_a_semantic_offer(tmp_path):
    studio, _, source, head, _, _ = owned_reference(tmp_path, "builder")
    project = head["seed"]["project_ref"]
    legacy = BuilderUIStudioService(state_dir=studio.state_dir, dev_scenarios_root=studio.dev_scenarios_root)
    assert legacy.activity_layout_offer(project) is None
    assert legacy.inventory(project)["base_revision"] == "001"
    assert source.is_dir()


def test_idea_without_a_materialized_webui_has_no_proportion_offer(tmp_path):
    source = tmp_path / "scenarios" / "new-idea"
    source.mkdir(parents=True)
    workflow = BuilderWorkflowService(tmp_path / "skills", source.parent, state_dir=tmp_path / "state")
    studio = BuilderUIStudioService(state_dir=workflow.state_dir, dev_scenarios_root=source.parent, workflow=workflow)
    assert studio.activity_layout_offer("scenario:new-idea") is None
    assert not (source / "webui.json").exists()
