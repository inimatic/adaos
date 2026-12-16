"""Seed only an isolated model-free PM publication for the installed tip witness."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

from adaos.e2e.activity_experience_conformance import advisory_activity_reference
from adaos.services.builder.authoring_scope import resolve_authoring_scope
from adaos.services.builder.generation_authoring import generation_publication_projection
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate


ROOT = Path(__file__).resolve().parents[2]
SCENARIO = "cw_native_pm"
PROJECT = "scenario:" + SCENARIO


def _helper():
    path = Path(__file__).with_name("qualify-composable-workspaces-native.py")
    spec = importlib.util.spec_from_file_location("cw_synthetic_advice_seed", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new directory inside an existing managed workspace .tmp task")
    args = parser.parse_args()
    out = args.out.resolve()
    if not out.is_relative_to((ROOT / ".tmp").resolve()) or not out.parent.is_dir() or out.exists():
        parser.error("Use a new child of an existing managed .tmp task; never modify a retained case")
    candidate, brief, oracle = advisory_activity_reference(ROOT, "pm")
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="project:" + SCENARIO)
    workflow = _helper().authority_workflow(out, PROJECT, "pm", raw_activity=True)
    gate = workflow.lifecycle_state("scenario", SCENARIO)
    store = PrototypePublications(workflow.state_dir)
    initial = store.prepare(compiled["semantic_document"], project_ref=PROJECT,
        change_id=gate["change"]["change_id"], revision="001", base_revision=gate["prototype"]["head_revision"],
        brief=brief, source_scope=resolve_authoring_scope(workflow, PROJECT))
    publication_ref = initial["publication_ref"]
    store.materialize(publication_ref)
    assert workflow.commit_prepared_prototype("scenario", SCENARIO, publication_ref,
                                              expected_generation=gate["generation"])["committed"]
    projection = generation_publication_projection(workflow, publication_ref=publication_ref)
    assert projection["is_current"] and projection["semantic_document"] == compiled["semantic_document"]
    assert not (workflow.project_root("scenario", SCENARIO) / "semantic.webui.json").exists()
    receipt = {"schema": "adaos.e2e.native_activity_advice_source.v1", "fixture_origin": "reviewed_model_free_PM_reference",
               "publication_ref": publication_ref, "project_ref": PROJECT, "semantic_digest": projection["semantic_digest"],
               "webui_digest": projection["webui_digest"], "expected": oracle, "provider_calls": 0, "external_publication": False}
    for name, value in (("authority-projection.json", projection), ("advice-fixture-receipt.json", receipt)):
        with (out / name).open("x", encoding="utf-8", newline="\n") as report:
            report.write(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    print(publication_ref)


if __name__ == "__main__":
    main()
