"""Joined C2 family closure at the actual Builder model-input boundary.

No provider credentials, model calls or owner effects are used in this cohort.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from adaos.sdk import ai
from adaos.sdk.builder import prototype
from adaos.sdk.llm import llm_client
from adaos.services import context_control
from adaos.services.builder.generation_plan import compile_generation_plan
from adaos.services.builder.personal_prototype import PersonalBuilderJobs
from adaos.services.builder.task_interpretation import admit_interpretation
from adaos.services.builder.task_spec import compile_task_spec, seal
from adaos.services.builder_context import digest
from adaos.services.builder_intent import _validated_interface_context
from adaos.services.contract_context_admission import (
    ContractInputRejected, admit_contract_input, dependency_closure,
    prepare_component_input, workspace_generation_scope,
)
from adaos.services.contract_projections import project_context_units, publish_context_units
from adaos.services.ui_component_contracts import (
    component_context_for_workspace, component_family_snapshot, project_component_contract,
)
from test_builder_task_interpretation import prepared


FIXTURES = Path(__file__).parent / "fixtures/composable_workspaces"


def fixture_brief(name="builder"):
    return json.loads((FIXTURES / f"{name}.brief.json").read_text(encoding="utf-8"))


def workspace_request(name, transport):
    # Reuse the real admitted TaskSpec/Brief path, adding a reviewed fixture
    # interface design; this is a wire witness, not a model-authored artifact.
    intent, task, proposal = prepared()
    _task, accepted = admit_interpretation(task, proposal, intent)
    brief = seal({**accepted, "interface_context": fixture_brief(name)["interface_context"]},
                 id_key="brief_id", prefix="brief:")
    task = compile_task_spec(intent, brief)
    context = prototype.model_context(brief, compact=True)
    schema = prototype.semantic_provider_contract(version="v2", brief=brief)
    plan = compile_generation_plan(task, model="selected", transport=transport,
                                   model_context_digest=digest(context), output_schema_digest=digest(schema))
    messages = [
        {"role": "system", "content": "Prototype stage authority."},
        {"role": "user", "content": json.dumps({"stable_builder_context": {
            "semantic_invariants": prototype.semantic_generation_guidance()}})},
        {"role": "user", "content": json.dumps({"builder_request": {
            "instruction": intent["statement"], "task_spec_ref": task["task_spec_id"],
            "generation_plan_ref": plan["generation_plan_id"], "prototype_brief": context}})},
    ]
    text = {"format": {"type": "json_schema", "strict": True, "schema": schema}}
    return plan, messages, text, context


def test_resource_renderer_selection_alone_does_not_admit_fixture_surface_grammar():
    brief = fixture_brief()
    brief["interface_context"]["layout"].pop("workspace")
    assert component_context_for_workspace(brief) is None
    schema = prototype.semantic_provider_contract(version="v2", brief=brief)
    assert "workspaceInspectionSurface" not in schema["$defs"]
    assert "workspaceConversationSurface" not in schema["$defs"]

    brief["interface_context"]["functional_surface_refs"] = ["ui.chat"]
    _validated_interface_context(brief["interface_context"])
    selected = component_context_for_workspace(brief)
    assert set(selected["required_ids"]) == {
        unit["id"] for unit in project_component_contract()["retrieval_units"]} | {"ui.chat"}
    schema = prototype.semantic_provider_contract(version="v2", brief=brief)
    assert "workspaceConversationSurface" in schema["$defs"]
    assert "workspaceInspectionSurface" not in schema["$defs"]
    brief["interface_context"]["capability_refs"].remove("ui.chat")
    with pytest.raises(ValueError, match="explicitly admitted"):
        _validated_interface_context(brief["interface_context"])


def test_family_projection_preserves_exact_locators_and_resolves_cross_family_dependencies():
    snapshot = component_family_snapshot()
    units = {unit["id"]: unit for unit in snapshot["retrieval_units"]}
    assert dependency_closure(snapshot, ["item.details"]) == [
        "item.details", "layout.group", "ui.actions", "ui.list"]
    assert {row["id"] for row in units["layout.group"]["content"]["mappings"]} >= {
        "workspace.group", "workspace.mode", "workspace.compact_peers"}
    for original in project_component_contract()["retrieval_units"]:
        assert units[original["id"]] == original
    assert publish_context_units(project_context_units(snapshot=snapshot))["status"] == "verified"
    malformed = copy.deepcopy(snapshot)
    malformed["retrieval_units"][0]["provenance"] = malformed["provenance"]
    with pytest.raises(ContractInputRejected, match="family_set_incompatible"):
        dependency_closure(malformed, ["item.details"])


def test_historical_family_set_reuses_constituent_capsules_without_promoting_another_owner(tmp_path):
    service = context_control.ContextControlService(tmp_path)
    base = project_component_contract()
    original = service.publish_component_projection(base)
    snapshot = component_family_snapshot()
    envelope, initial = prepare_component_input({"messages": [{"role": "user", "content": "Inspect exact result."}]},
                                                snapshot=snapshot, required_ids=["item.details"])
    assert initial["required_closure"] == ["item.details", "layout.group", "ui.actions", "ui.list"]
    result = service.admit_model_input(envelope, snapshot=snapshot, required_ids=["item.details"],
                                       run_ref="workspace:retained-context")
    assert service.get_artifact(result["snapshot_ref"]) == snapshot
    plan = service.get_artifact(result["context_receipt"]["plan_ref"])
    selected = [service.get_capsule(row["ref"], include_content=True) for row in plan["selected"]]
    assert {row["artifact"]["content"]["id"] for row in selected} == set(initial["required_closure"])
    actual = {row["artifact"]["content"]["id"]: row for row in selected}
    for identity in ("ui.actions", "ui.list"):
        assert actual[identity]["capsule_id"] == original["capsules"][identity]["capsule_id"]
    assert actual["item.details"]["artifact"]["content"]["provenance"]["contract_id"] == "ui.workspace_observation"
    with pytest.raises(KeyError):
        service.get_binding(subject_ref="component:item.details", purpose="builder.contract_input", audience="builder")
    with pytest.raises(context_control.ContextConflict, match="not an active"):
        service.publish_component_projection(snapshot)


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_native_adapter_seals_exact_workspace_context_for_root_and_personal(name, tmp_path, monkeypatch):
    service = context_control.ContextControlService(tmp_path)
    monkeypatch.setattr(context_control, "ContextControlService", lambda: service)
    root_plan, root_messages, text, context = workspace_request(name, "root")
    root, _ = llm_client._llm_root_payload(root_messages, model="selected", text=text,
        request_id=f"{name}-root", generation_plan=root_plan)
    scope = workspace_generation_scope(root_messages, root_plan)
    assert scope["required_ids"] == context["component_family_context"]["required_ids"]
    receipt = admit_contract_input(root, snapshot=scope["snapshot"], required_ids=scope["required_ids"])
    assert receipt["binding_availability"] == "not_assessed" and receipt["tool_scope"] == []
    assert set(receipt["required_closure"]) >= {"ui.chat", "feedback.taskProgress", "ui.list", "item.details", "layout.group"}
    captures = []
    monkeypatch.setattr(ai, "submit", lambda **value: captures.append(value) or {
        "job_id": "fixture-model-adapter", "status": "queued", "input_digest": "test-transport-only"})
    personal_plan, personal_messages, personal_text, _ = workspace_request(name, "personal")
    PersonalBuilderJobs({"builder_ai_resource_ref": ai.RESOURCE_REF,
        "builder_subscription_output_policy": "provider_default", "builder_ai_expected_binding": "test-only",
        "builder_llm_model": "selected"}).submit(personal_messages, model="selected",
            request_id=f"{name}-personal", text=personal_text, generation_plan=personal_plan)
    assert len(captures) == 1
    assert captures[0]["instructions"] == root["instructions"]
    assert captures[0]["text"] == root["text"]


@pytest.mark.parametrize(("fault", "error"), [
    ("no_plan", "workspace_plan_required"),
    ("no_pin", "workspace_snapshot_conflict"),
    ("stale_pin", "workspace_snapshot_conflict"),
    ("changed_task", "workspace_plan_required"),
])
def test_workspace_context_cannot_be_selected_or_rebased_by_an_unpinned_carrier(fault, error):
    plan, messages, _text, _context = workspace_request("builder", "root")
    request = json.loads(messages[-1]["content"])
    brief = request["builder_request"]["prototype_brief"]
    if fault == "no_plan":
        plan = None
    elif fault == "no_pin":
        brief.pop("component_family_context")
    elif fault == "stale_pin":
        brief["component_family_context"]["family_sources"] = []
    else:
        brief["interface_context"]["acceptance"][0]["statement"] += " changed"
    messages[-1]["content"] = json.dumps(request)
    with pytest.raises(ContractInputRejected, match=error):
        workspace_generation_scope(messages, plan)
