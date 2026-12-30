"""Isolated owner-journal witnesses used by Core and the browser cohort.

No real installation, external model, human approval or network action is
performed. The ordinary Application journal and Automation source gates own
these test observations; the browser transport explicitly replays their cuts.
"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

from adaos.domain.application import ApplicationOperation
from adaos.domain.artifact_release import canonical_payload_digest as digest
from adaos.services.applications.operation_activity import activity_snapshot
from adaos.services.applications.store import ApplicationStore
from adaos.services.builder.automation_sources import capture_automation_sources
from adaos.services.builder.data_modes import normalize_binding_state, put_profile, select_profile
from adaos.services.builder.prototype_acceptance import build_prototype_acceptance
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder_intent import capture_intent
from adaos.services.builder.workspace_owner_bindings import ObservationOwnerScope, selected_observation_profile
from adaos.services.skill_factory_sources import materialize_source_snapshot

SCOPE = ObservationOwnerScope("user:owner", "subnet:local", "desktop", "owner-node")

def accepted_reference(fixtures: Path, state: Path, name: str, *, decision_fixture: bool = False,
                       preview_fixture: bool = False, nested_analytics: bool = False, result_review: bool = False):
    brief = json.loads((fixtures / f"{name}.brief.json").read_text(encoding="utf-8"))
    document = json.loads((fixtures / f"{name}.semantic.webui.json").read_text(encoding="utf-8"))
    project = f"scenario:{name}_reference"
    if preview_fixture or nested_analytics or result_review:
        from adaos.e2e.composable_workspace_conformance import (
            workspace_analytics_reference, workspace_preview_reference, workspace_result_review_reference,
        )
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
        candidate=json.loads((fixtures / f"{name}.candidate.json").read_text(encoding="utf-8"))
        if preview_fixture:
            candidate,brief=workspace_preview_reference(candidate,brief,name)
        if nested_analytics:
            candidate, brief = workspace_analytics_reference(candidate, brief)
        if result_review:
            candidate, brief = workspace_result_review_reference(candidate, brief)
        document=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref=project)["semantic_document"]
    if decision_fixture and not result_review:
        if name != "pm":
            raise ValueError("Use the independently specified PM decision fixture")
        surface = next(row for row in document["capability_surfaces"] if row["id"] == "pm-next")
        surface.update(capability_ref="feedback.taskProgress", binding_contract="adaos.ui.task_progress.v1",
            fixture={"id":"review-unbound","revision":0,"status":"unknown",
                     "label":{"en":"Exact result review not bound","ru":"Согласование точного результата не подключено"},
                     "message":None,"progress":None,"stages":[]},
            proof={"kind":"operation_observation","status":"unknown"})
    publications = PrototypePublications(state)
    publication = publications.prepare(document, brief=brief, project_ref=project, change_id="fixture-change", revision="002")
    publication = publications.load(publication["publication_ref"])
    compiled = publication["compiled"]
    intent = capture_intent(brief["problem"]["value"])
    meaning = {"publication_ref": publication["publication_ref"], "brief_ref": brief["brief_id"], "brief_digest": brief["digest"],
               "intent_ref": intent["intent_id"], "intent_digest": intent["digest"], "semantic_digest": compiled["semantic_digest"]}
    # This is an explicitly isolated acceptance fixture, not a human verdict
    # over an installed application. The ordinary acceptance schema/evaluation
    # gate still owns source identity and required behavior/visual references.
    acceptance = build_prototype_acceptance(acceptance_id="fixture:workspace-acceptance",
        project_ref=project, change_id="fixture-change", revision="002", webui=compiled["webui"],
        request=brief["problem"]["value"], reviewer={"id": "fixture-reviewer", "kind": "human"},
        behavior_checks=[{"id": "render.ready", "status": "passed", "evidence_refs": ["fixture:isolated-render"]}],
        visual_checks=[{"breakpoint": mode, "viewport": {"width": width, "height": 800},
                       "status": "passed", "evidence_ref": "fixture:isolated-" + mode} for mode, width in (("wide",1440),("compact",390))],
        prototype_resources=compiled["prototype_resources"], locale_dictionaries=compiled["locale_dictionaries"],
        intent=intent, prototype_brief=brief, meaning_evidence=meaning)
    return publication, acceptance


def setup_reference(fixtures: Path, tmp_path: Path, name: str = "builder"):
    state = tmp_path / "state"
    publication, acceptance = accepted_reference(fixtures, state, name)
    document = publication["document"]
    project = publication["seed"]["project_ref"]
    store = ApplicationStore(state)
    # Actual durable domain journal and public owner activity projector. No
    # installation/publication worker, credentials or network is invoked.
    plan = {"webspace_id": SCOPE.webspace_id, "target_version": "0.2.0", "action": "update"}
    operation = store.put_operation(ApplicationOperation(operation_id="applifecycle." + "1"*32,
        application_id="translation-example", kind="update", status="applying", actor_ref=SCOPE.actor_ref,
        subnet_ref=SCOPE.subnet_ref, plan_digest=digest(plan), idempotency_key="fixture:exact-operation",
        expected_revision=1, revision=1, plan=plan))
    surface = next(row for row in document["capability_surfaces"] if row["capability_ref"] == "feedback.taskProgress")
    ref = "surface:" + surface["id"]
    profile = {"schema":"adaos.builder.binding_profile.v1", "profile_id":"fixture:reviewed-observation", "mode":"sandbox",
        "logical_schema_ref":"adaos.ui.task_progress.v1", "source_ref":"application-operation:" + operation.operation_id,
        "sensitivity":"internal", "capabilities":["feedback.taskProgress"], "read_policy":"sandbox", "write_policy":"none",
        "owner":"application:translation-example", "expires_at":None, "redaction":"policy",
        "implementation_mappings":[{"logical_ref":ref, "implementation_ref":"application-operation:"+operation.operation_id, "status":"mapped"}],
        "workspace_observation_bindings":[{"surface_ref":ref, "expected_surface_digest":digest(surface),
            "binding_contract":"adaos.ui.task_progress.v1", "application_id":operation.application_id,
            "operation_id":operation.operation_id,"webspace_id":SCOPE.webspace_id,"node_id":SCOPE.node_id}]}
    binding_state = put_profile(normalize_binding_state({}, project_ref=project), profile)
    binding_state = select_profile(binding_state, profile["profile_id"], phase="prototype", confirmed=True)
    return publication, acceptance, selected_observation_profile({"data_binding": binding_state}), state, store, operation, surface


def setup_decision_reference(fixtures: Path, state: Path, address: dict, scope: ObservationOwnerScope, *,
                             preview_fixture: bool = False, nested_analytics: bool = False, result_review: bool = False):
    """One explicitly reviewed fixture-to-owner port, with no human/production claim."""
    publication, acceptance = accepted_reference(fixtures, state, "pm", decision_fixture=True,
        preview_fixture=preview_fixture, nested_analytics=nested_analytics, result_review=result_review)
    surface = next(row for row in publication["document"]["capability_surfaces"] if row["id"] == "pm-next")
    ref = "surface:" + surface["id"]
    implementation = address["projection_id"]
    profile = {"schema":"adaos.builder.binding_profile.v1", "profile_id":"fixture:reviewed-decision", "mode":"sandbox",
        "logical_schema_ref":"adaos.ui.task_progress.v1", "source_ref":implementation,
        "sensitivity":"internal", "capabilities":list(dict.fromkeys(["feedback.taskProgress", surface["capability_ref"]])),
        "read_policy":"sandbox", "write_policy":"none",
        "owner":"builder.semantic_options", "expires_at":None, "redaction":"policy",
        "implementation_mappings":[{"logical_ref":ref,"implementation_ref":implementation,"status":"mapped"}],
        "workspace_observation_bindings":[{"surface_ref":ref,"expected_surface_digest":digest(surface),
            "binding_contract":"adaos.ui.task_progress.v1","decision_address":address,
            "webspace_id":scope.webspace_id,"node_id":scope.node_id}]}
    binding_state = put_profile(normalize_binding_state({}, project_ref=publication["seed"]["project_ref"]), profile)
    binding_state = select_profile(binding_state, profile["profile_id"], phase="prototype", confirmed=True)
    return publication, acceptance, selected_observation_profile({"data_binding":binding_state}), surface


def add_preview_binding(publication: dict, profile: dict, address: dict, scope: ObservationOwnerScope):
    """Build the explicitly reviewed heterogeneous read-only port bundle."""
    profile = json.loads(json.dumps(profile))
    surface = next(row for row in publication["document"]["capability_surfaces"] if row["capability_ref"] == "visual.workspacePreview")
    ref = "surface:" + surface["id"]
    implementation = "preview-operation:" + address["operation_id"]
    profile["logical_schema_ref"]="adaos.builder.workspace_observation_binding.v1"
    profile["capabilities"].append("visual.workspacePreview")
    profile["implementation_mappings"].append({"logical_ref":ref,"implementation_ref":implementation,"status":"mapped"})
    profile["workspace_observation_bindings"].append({"surface_ref":ref,"expected_surface_digest":digest(surface),
        "binding_contract":"adaos.ui.workspace_preview.v1","preview_address":address,
        "webspace_id":scope.webspace_id,"node_id":scope.node_id})
    binding_state=put_profile(normalize_binding_state({},project_ref=publication["seed"]["project_ref"]),profile)
    binding_state=select_profile(binding_state,profile["profile_id"],phase="prototype",confirmed=True)
    return selected_observation_profile({"data_binding":binding_state})



def browser_owner_observation_packet(fixtures: Path, root: Path) -> dict:
    from adaos.services.skill_factory_worker import LocalSkillFactoryWorker

    packet = {"schema": "adaos.e2e.workspace_owner_observation.v1", "scope": "isolated owner journal; fixture transport only", "references": {}}
    for name in ("builder", "pm"):
        work = root / name
        publication, acceptance, profile, state, store, operation, surface = setup_reference(fixtures, work, name)
        before = activity_snapshot(state, operation.application_id, SCOPE.webspace_id)
        source = work / "dev/scenarios" / f"{name}_reference"
        source.mkdir(parents=True)
        (source / "webui.json").write_text(json.dumps(publication["compiled"]["webui"]), encoding="utf-8")
        reference = capture_automation_sources(workflow=SimpleNamespace(_committed_prototype_publication=lambda *_: publication),
            object_type="scenario", object_id=source.name, acceptance=acceptance, state_dir=state,
            artifacts=[("scenario", source.name, source)], attachments=[], created_at="2026-12-10T00:00:00Z",
            observation_profile=profile, observation_scope=SCOPE)
        worker_space = work / "worker-source"
        materialize_source_snapshot(state_dir=state, reference=reference, workspace=worker_space)
        worker = LocalSkillFactoryWorker(state_dir=state, repo_root=work, dev_skills_root=work / "dev/skills", dev_scenarios_root=source.parent)
        worker._sync_artifacts({"target": {"type": "scenario", "id": source.name}, "forge": {"source_snapshot": reference}}, worker_space)
        webui = json.loads((source / "webui.json").read_text(encoding="utf-8"))
        receipt = json.loads((source / "workspace.owner-bindings.json").read_text(encoding="utf-8"))
        # Unrelated operations can coexist in the same normal owner feed;
        # the application remains pinned to the reviewed exact task.
        other_plan = {**operation.plan, "action":"install"}
        other = store.put_operation(ApplicationOperation(operation_id="applifecycle." + "2"*32,
            application_id=operation.application_id, kind="install", status="applying", actor_ref=SCOPE.actor_ref,
            subnet_ref=SCOPE.subnet_ref, plan_digest=digest(other_plan), idempotency_key="fixture:other-operation",
            expected_revision=1, revision=1, plan=other_plan))
        store.save_operation(replace(operation, revision=2, status="failed", result={"error":{"message":"fixture preflight failed"}}), expected_revision=1)
        after = activity_snapshot(state, operation.application_id, SCOPE.webspace_id)
        foreign = {"items": [row for row in after["items"] if row["task"]["id"] == other.operation_id]}
        assert len(foreign["items"]) == 1 and len(after["items"]) == 2
        dictionaries = {}
        for definition in webui["ui"]["application"].get("resources", {}).values():
            if definition.get("role") == "i18n":
                dictionaries[definition["locale"]] = json.loads((source / definition["path"]).read_text(encoding="utf-8"))
        packet["references"][name] = {"webui": webui, "receipt": receipt, "dictionaries": dictionaries,
            "source_snapshot_digest": reference["digest"], "task_id": operation.operation_id, "widget_id": surface["id"],
            "before": before, "after": after, "missing": foreign,
            "other_application": activity_snapshot(state, "other-application", SCOPE.webspace_id)}
    return packet
