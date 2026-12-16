"""Readmit two real, retained Builder results; use no model or network.

This verifies the autonomous bounded Core effect on a native publication. It
does not suggest that the original managed-source run was a native publish,
that inference was repeated, or that a user accepted a real application.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from hashlib import sha256
from pathlib import Path

from jsonschema import Draft202012Validator

from adaos.e2e.activity_design_conformance import retained_compiler_payload
from adaos.services.builder.authoring_scope import resolve_authoring_scope
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder.semantic_admission import SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService, digest, reduce_graph
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
from adaos.services.builder.workflow import BuilderWorkflowService
from adaos.services.resources.prototype import PrototypeResourceService


PROJECT = "scenario:cw_native_pm"
SCENARIO = PROJECT.partition(":")[2]


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _helper():
    path = Path(__file__).with_name("qualify-composable-workspaces-native.py")
    spec = importlib.util.spec_from_file_location("cw_retained_source_replay", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def qualify(primary: Path, followup: Path, out: Path, *, stage_review: bool = False) -> dict:
    for path in (primary, followup, out):
        if not {".tmp", "tmp"}.intersection(path.parts):
            raise ValueError("Use only the managed synthetic qualification paths")
    if out.exists() or out.is_relative_to(primary) or out.is_relative_to(followup):
        raise ValueError("A fresh isolated output must never overwrite retained evidence")

    prepared = read(primary / "prepared.json")
    brief = prepared["prototype_brief"]
    raw = read(primary / "actual-candidate.json")
    primary_job = read(primary / "generation-job.json")
    assert primary_job["status"] == "succeeded" and json.loads(primary_job["output_text"]) == raw
    Draft202012Validator(prepared["provider_output_schema"]).validate(raw)
    compiled = compile_semantic_prototype_candidate(raw, brief=brief, project_ref="project:" + SCENARIO)
    retained_compiler_payload(read(primary / "compiled.json"), compiled)

    model_result = read(followup / "followup-proposal.json")
    prior_admission = read(followup / "followup-admission.json")
    prior_workflow = BuilderWorkflowService(followup / "managed-skills", followup / "managed-scenarios",
                                           state_dir=followup / "managed-state")
    prior_service = SemanticAdmissionService(SemanticGraphService(prior_workflow))
    _, prior_path = prior_service._location(PROJECT, prior_admission["admission_id"])
    retained = read(prior_path.with_suffix(".model.json"))
    wire = retained["job"]
    assert retained["request_digest"] == digest(retained["request"]) and retained["status"] == "completed"
    assert retained["result"] == model_result and model_result["model_calls"] == 1 and wire["status"] == "completed"
    assert wire["job_id"] == retained["job_id"] == model_result["root_job_id"]
    assert json.loads(wire["output_text"]) == model_result["proposal"], "Use the actual unmodified model proposal"
    assert prior_admission["base_hash"] == model_result["request"]["base_hash"] == compiled["semantic_digest"]

    # Register a new authoritative Prototype from the exact retained source.
    # The helper creates only a neutral initial canvas; no target renderer or
    # mutable semantic source is installed in its DEV tree.
    workflow = _helper().authority_workflow(out, PROJECT, "pm", raw_activity=True)
    store = PrototypePublications(workflow.state_dir)
    gate = workflow.lifecycle_state("scenario", SCENARIO)
    source = workflow.project_root("scenario", SCENARIO)

    def files():
        return {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}

    seed = store.prepare(compiled["semantic_document"], project_ref=PROJECT, change_id=gate["change"]["change_id"],
        revision="001", base_revision=gate["prototype"]["head_revision"], brief=brief,
        source_scope=resolve_authoring_scope(workflow, PROJECT))
    initial_ref = seed["publication_ref"]
    store.materialize(initial_ref)
    workflow.commit_prepared_prototype("scenario", SCENARIO, initial_ref, expected_generation=gate["generation"])
    before_bytes, before = files(), workflow.lifecycle_state("scenario", SCENARIO)

    service = SemanticAdmissionService(SemanticGraphService(workflow))
    masks = {row["ref"]: row["properties"] for row in prior_admission["write_masks"]}
    packet = service.begin(project_ref=PROJECT, **model_result["request"]["source_request"],
        write_refs=list(masks), write_properties=masks, operation_kinds=prior_admission["operation_kinds"],
        max_ops=prior_admission["max_ops"])
    assert packet["base_publication_ref"] == initial_ref and packet["base_hash"] == prior_admission["base_hash"]
    assert packet["write_masks"] == prior_admission["write_masks"]
    planned = service.prepare(project_ref=PROJECT, admission_id=packet["admission_id"], proposal=model_result["proposal"])
    request = planned["request"]
    assert planned["status"] == "planned" and request["ops"] == model_result["request"]["ops"]
    assert workflow.lifecycle_state("scenario", SCENARIO) == before and files() == before_bytes

    provenance = {"primary_job": primary_job["job_id"], "followup_job": wire["job_id"],
                  "wire_request_digest": retained["request_digest"], "proposal_digest": digest(model_result["proposal"]),
                  "output_text_digest": "sha256:" + sha256(wire["output_text"].encode("utf-8")).hexdigest()}
    if stage_review:
        from adaos.services.builder.generation_authoring import generation_publication_projection

        # A distinct immutable predecessor for the real attended witness.
        # Staging verifies the retained proposal and exact scope, but does not
        # record a response, move the source, or materialize a successor.
        helper = _helper()
        for name, value in (("authority-projection.json", generation_publication_projection(workflow, publication_ref=initial_ref)),
                            ("prepared.json", prepared), ("actual-candidate.json", raw), ("compiled.json", compiled),
                            ("primary-oracle.json", read(primary / "primary-oracle.json"))):
            helper.write(out / name, value)
        # A local proof fixture may replay these exact retained response bytes
        # through a closed AI transport. No credentials, original wire input
        # or claimed usage are carried into the isolated browser stand.
        helper.write(out / "provider-replay.json", {
            "schema": "adaos.e2e.retained_semantic_provider_response.v1", "provenance": provenance,
            "project_ref": PROJECT, "publication_ref": initial_ref, "semantic_digest": packet["base_hash"],
            "statement": request["source_request"]["instruction"], "write_properties": masks,
            "model": model_result["requested_model"], "reasoning_effort": model_result["reasoning_effort"],
            "output_mode": model_result["output_mode"], "output_text": wire["output_text"],
        })
        assert not (source / "semantic.webui.json").exists()
        return {"schema": "adaos.e2e.native_semantic_review_source.v1", "native_base_ref": initial_ref,
                "native_base_digest": packet["base_hash"], "provenance": provenance, "admitted_properties": masks,
                "new_inference_calls": 0, "semantic_effect_applied": False, "revision": "001"}

    runtime = PrototypeResourceService(state_dir=workflow.state_dir)

    def records(value):
        return {row["resource_ref"]: runtime.snapshot(row["resource_type"])["records"]
                for row in value["compiled"]["prototype_resources"]}

    original_records = records(seed)
    effect = service.graph.apply(request)
    successor = store.load(effect["publication_ref"])
    after = workflow.lifecycle_state("scenario", SCENARIO)
    assert successor["seed"]["previous_publication_ref"] == initial_ref and store.load(initial_ref) == seed
    assert successor["document"] == read(followup / "followup-compiled.json")["semantic_document"]
    assert successor["brief"] == seed["brief"] and successor["seed"]["source_scope"] == seed["seed"]["source_scope"]
    assert records(successor) == records(seed) == original_records
    assert files() == before_bytes and not (source / "semantic.webui.json").exists()
    assert before["delivery"] == after["delivery"] and before["automation"]["status"] == after["automation"]["status"]
    assert after["generation"] == before["generation"] + 1 and effect["model_calls"] == 0
    assert service.graph.apply(request) == {**effect, "replayed": True}
    assert reduce_graph(successor["document"], effect["inverse_ops"], write_refs=request["write_refs"])["semantic_document"] == seed["document"]
    return {
        "schema": "adaos.e2e.native_semantic_evolution_replay.v1",
        "scope": "explicitly bounded synthetic Core effect; not a new inference or production/user adoption",
        "provenance": provenance,
        "before": {"publication_ref": initial_ref, "semantic_digest": packet["base_hash"], "revision": "001"},
        "after": {"publication_ref": effect["publication_ref"], "semantic_digest": effect["semantic_digest"],
                  "renderer_digest": effect["artifact_digest"], "revision": effect["revision"]},
        "admitted_properties": masks, "exact_operations": request["ops"], "new_inference_calls": 0,
        "working_copy_unchanged": True, "runtime_records_preserved": True, "same_brief_and_scope": True,
        "no_automation_or_release": True, "replay_is_idempotent": True, "exact_inverse_replay": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retained-primary", required=True, type=Path)
    parser.add_argument("--retained-followup", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--stage-reviewed-source", action="store_true", help="Retain only the exact immutable review base")
    args = parser.parse_args()
    out = args.output.resolve()
    result = qualify(args.retained_primary.resolve(), args.retained_followup.resolve(), out,
                     stage_review=args.stage_reviewed_source)
    report = out / "receipt.json"
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    revision = result["revision"] if args.stage_reviewed_source else result["after"]["revision"]
    print(json.dumps({"ok": True, "receipt": str(report), "revision": revision, "new_inference_calls": 0}))
