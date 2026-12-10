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
from adaos.services.builder.personal_prototype import PersonalBuilderJobs
from adaos.services.builder_intent import _validated_interface_context
from adaos.services.contract_context_admission import (
    ContractInputRejected, admit_contract_input, dependency_closure,
    prepare_component_input, workspace_generation_scope,
)
from adaos.services.contract_projections import project_context_units, publish_context_units
from adaos.services.ui_component_contracts import (
    component_context_for_workspace, component_family_snapshot, project_component_contract,
)


FIXTURES = Path(__file__).parent / "fixtures/composable_workspaces"


def fixture_brief(name="builder"):
    return json.loads((FIXTURES / f"{name}.brief.json").read_text(encoding="utf-8"))


def reference_inputs(name, *, preview=False):
    candidate = json.loads((FIXTURES / f"{name}.candidate.json").read_text(encoding="utf-8"))
    brief = fixture_brief(name)
    if preview:
        from adaos.e2e.composable_workspace_conformance import workspace_preview_reference
        candidate, brief = workspace_preview_reference(candidate, brief, name)
    return candidate, brief


def workspace_request(name, transport, *, preview=False):
    from adaos.e2e.composable_workspace_conformance import workspace_generation_inputs
    return workspace_generation_inputs(reference_inputs(name, preview=preview)[1], transport=transport, model="selected")


def test_resource_renderer_selection_alone_does_not_admit_fixture_surface_grammar():
    brief = fixture_brief()
    brief["interface_context"]["layout"].pop("workspace")
    brief["interface_context"].pop("functional_surface_refs")
    brief["interface_context"].pop("functional_only")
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
@pytest.mark.parametrize("preview", [False, True])
def test_native_adapter_seals_exact_workspace_context_for_root_and_personal(name, preview, tmp_path, monkeypatch):
    service = context_control.ContextControlService(tmp_path)
    monkeypatch.setattr(context_control, "ContextControlService", lambda: service)
    root_plan, root_messages, text, context = workspace_request(name, "root", preview=preview)
    root, _ = llm_client._llm_root_payload(root_messages, model="selected", text=text,
        request_id=f"{name}-root", generation_plan=root_plan)
    scope = workspace_generation_scope(root_messages, root_plan)
    assert scope["required_ids"] == context["component_family_context"]["required_ids"]
    receipt = admit_contract_input(root, snapshot=scope["snapshot"], required_ids=scope["required_ids"])
    assert receipt["binding_availability"] == "not_assessed" and receipt["tool_scope"] == []
    assert set(receipt["required_closure"]) >= {"ui.chat", "feedback.taskProgress", "ui.list", "item.details", "layout.group"}
    assert ("visual.workspacePreview" in receipt["required_closure"]) is preview
    captures = []
    monkeypatch.setattr(ai, "submit", lambda **value: captures.append(value) or {
        "job_id": "fixture-model-adapter", "status": "queued", "input_digest": "test-transport-only"})
    personal_plan, personal_messages, personal_text, _ = workspace_request(name, "personal", preview=preview)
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


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_reviewed_surface_only_profile_excludes_unreachable_resource_grammar_and_context(name):
    brief = fixture_brief(name)
    selected = component_context_for_workspace(brief)
    assert selected is not None
    assert not {"ui.table", "ui.form", "ui.queryToolbar"} & set(selected["required_ids"])
    schema = prototype.semantic_provider_contract(version="v2", brief=brief)
    for property_name in ("resources", "views", "commands", "relationships", "representative_states"):
        assert schema["properties"][property_name]["maxItems"] == 0
    assert not {"resource", "view", "command", "field", "queryControl"} & set(schema["$defs"])
    assert "workspaceConversationSurface" in schema["$defs"]
    assert "workspaceInspectionSurface" in schema["$defs"]
    # The compact profile is explicitly selected, not inferred from whichever
    # elements a model happens to emit in a resource-oriented application.
    mixed = copy.deepcopy(brief)
    mixed["interface_context"].pop("functional_only")
    assert {"ui.table", "ui.form", "ui.queryToolbar"} <= set(component_context_for_workspace(mixed)["required_ids"])
    general = prototype.semantic_provider_contract(version="v2", brief=mixed)
    assert "resource" in general["$defs"] and "view" in general["$defs"]


def test_functional_only_profile_rejects_resource_selection_and_view_group():
    brief = fixture_brief()
    context = brief["interface_context"]
    context["initial_selection"] = {"resource_ref": "invented", "record_id": "invented"}
    with pytest.raises(ValueError, match="no resource selection"):
        _validated_interface_context(context)
    context["initial_selection"] = None
    context["layout"]["workspace"]["groups"][0]["members"][0]["ref"] = "view:invented"
    with pytest.raises(ValueError, match="cannot reference resource views"):
        _validated_interface_context(context)


@pytest.mark.parametrize("name", ["builder", "pm"])
@pytest.mark.parametrize("preview", [False, True])
def test_ordinary_native_task_preparation_preserves_reviewed_workspace_through_replay_and_compiler(name, preview, tmp_path, monkeypatch):
    from adaos.e2e.composable_workspace_conformance import native_reference_candidate, native_workspace_generation_inputs
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
    source, seed = reference_inputs(name, preview=preview)
    prepared, messages, text, submissions = native_workspace_generation_inputs(seed, journal_dir=tmp_path / "journal")
    assert submissions == 1  # Fixture transport only, no model inference.
    assert prepared["interpretation_receipt"]["provider_calls"] == 0
    assert prepared["task_spec"]["reviewed_interface_context"] == seed["interface_context"]
    assert prepared["prototype_brief"]["interface_context"] == seed["interface_context"]
    assert prepared["output_locales"] == ["en", "ru"]
    assert prepared["generation_plan"]["route"] == "two_stage"
    repeat, repeated_messages, repeated_text, repeated_submissions = native_workspace_generation_inputs(seed, journal_dir=tmp_path / "journal")
    assert repeated_submissions == 0 and repeat["generation_plan"] == prepared["generation_plan"]
    assert repeated_messages == messages and repeated_text == text
    service = context_control.ContextControlService(tmp_path / "context")
    monkeypatch.setattr(context_control, "ContextControlService", lambda: service)
    root, _ = llm_client._llm_root_payload(messages, model="fixture-model-not-submitted", text=text,
        request_id=name + "-native-pipeline", generation_plan=prepared["generation_plan"])
    scope = workspace_generation_scope(messages, prepared["generation_plan"])
    receipt = admit_contract_input(root, snapshot=scope["snapshot"], required_ids=scope["required_ids"])
    assert receipt["status"] == "admitted" and receipt["tool_scope"] == []
    candidate = native_reference_candidate(source, prepared)
    result = compile_semantic_prototype_candidate(candidate, brief=prepared["prototype_brief"], project_ref=f"fixture:cw-{name}")
    assert len(result["representative_surface_checks"]) == 7 + int(preview)
    assert result["semantic_document"]["layout"]["workspace"] == seed["interface_context"]["layout"]["workspace"]


def test_reviewed_workspace_labels_keep_exact_language_slots_independently_of_provider_surface_locales():
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    from jsonschema import Draft202012Validator
    seed = fixture_brief()
    context = copy.deepcopy(seed["interface_context"])
    context["layout"]["workspace"]["mode_switcher"]["modes"][0]["label"].pop("ru")
    reviewed = compile_prototype_brief(capture_intent(seed["problem"]["value"]), interface_context=context)
    schema = prototype.semantic_provider_contract(version="v2", brief=reviewed, locales=("ru",))
    validator = Draft202012Validator({"$ref": "#/$defs/workspaceText", "$defs": schema["$defs"]})
    assert validator.is_valid({"en": "Basic"})
    assert validator.is_valid({"en": "Pro", "ru": "Pro"})
    assert not validator.is_valid({"ru": "Unsupported shape in the reviewed labels"})
    # New owner text is still restricted to the requested output locale.
    surface = Draft202012Validator({"$ref": "#/$defs/surfaceText", "$defs": schema["$defs"]})
    assert surface.is_valid({"ru": "Пример"}) and not surface.is_valid({"en": "Example"})
