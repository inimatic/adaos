import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.builder.automation_form_contract import (
    ARTIFACT_KEY,
    RULE_ID,
    assigned_form_contract,
    compile_form_contract,
    form_browser_checks,
    required_form_prompt,
)
from adaos.services.builder.automation_sources import accepted_automation_form_contract
from adaos.services.builder_context import compile_automation_prompt
from adaos.services.prompt_rules import select_prompt_rules
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.skill_factory_worker import LocalSkillFactoryWorker


@pytest.fixture
def accepted_form():
    opener = {
        "type": "input.commandBar", "id": "keys", "inputs": {"buttons": [{"id": "create"}]},
        "actions": [{"on": "click:create", "type": "navigateModal", "params": {"modalId": "create"}}],
    }
    form = {"id": "form", "type": "ui.form", "inputs": {"closeOnSuccess": True,
            "fields": [{"id": "name", "type": "shortText", "required": True}]},
            "actions": [{"id": "save", "on": "submit", "type": "resourceOperation", "target": "prototype.records",
                         "params": {"operation_id": "create"}}]}
    app = {"desktop": {"pageSchema": {"widgets": [opener]}},
           "modals": {"create": {"schema": {"widgets": [{"id": "group", "type": "layout.group", "children": [form]}]}}}}
    webui = {"schema": "adaos.webui.v1", "ui": {"application": app}}
    acceptance = {"revision": "005", "webui_digest": prototype_webui_digest(webui)}
    plan = compile_form_contract(webui, scenario_id="demo", acceptance=acceptance)
    after = copy.deepcopy(webui)
    target_form = after["ui"]["application"]["modals"]["create"]["schema"]["widgets"][0]["children"][0]
    target_form["actions"][0].update(type="callSkill", target="demo.create")
    target_form["interaction"] = {"submit": {"enterKey": "submit"}}
    return webui, acceptance, plan, after, target_form


@pytest.mark.parametrize("strategy", ["full", "adaptive", "core"])
def test_nested_message_and_browser_obligations_survive_prompt_compaction(accepted_form, strategy):
    _, acceptance, plan, candidate, _ = accepted_form
    request = {"artifacts": {"prototype_acceptance": acceptance, ARTIFACT_KEY: plan}}
    assert assigned_form_contract(request, scenario_id="demo") == plan
    capsule = next(item for item in select_prompt_rules(target_type="scenario", evidence="", required_rule_ids=(RULE_ID,))
                   if item["id"] == RULE_ID)
    assert capsule["selection_reason"] == ["admitted_contract"]
    prompt, _ = compile_automation_prompt(required_form_prompt(plan, capsule), projection={},
                                          packet_ref="fixture", strategy=strategy)
    assert "Required Automation form contract" in prompt
    assert "Declare initial focus" in prompt
    assert "modal:create/widget:form" in prompt
    assert plan["contract_id"] in prompt
    assert form_browser_checks(plan, candidate) == [{"ref": "modal:create/widget:form", "modal_id": "create",
        "form_id": "form", "target": "demo.create", "close_on_success": True, "widget_id": "keys",
        "command_id": "create", "field_id": "name"}]


def test_tool_binding_change_cannot_drop_accepted_close_behavior(accepted_form):
    _, _, plan, candidate, form = accepted_form
    form["inputs"]["closeOnSuccess"] = False
    with pytest.raises(ValueError, match="close-on-success behavior"):
        form_browser_checks(plan, candidate)
    form["actions"].append({"id": "save", "on": "submit", "type": "closeModal"})
    assert form_browser_checks(plan, candidate)[0]["close_on_success"] is True


def test_sealed_contract_rejects_modified_and_cross_project_inputs(accepted_form):
    _, acceptance, plan, _, _ = accepted_form
    request = {"artifacts": {"prototype_acceptance": acceptance, ARTIFACT_KEY: plan}}
    with pytest.raises(ValueError, match="different accepted Prototype"):
        assigned_form_contract(request, scenario_id="another-app")
    plan["forms"][0]["close_on_success"] = False
    with pytest.raises(ValueError, match="content identity"):
        assigned_form_contract(request, scenario_id="demo")


def test_admission_uses_retained_prototype_after_the_first_automation(tmp_path, accepted_form):
    webui, acceptance, plan, candidate, _ = accepted_form
    acceptance = {**acceptance, "schema": "adaos.builder.prototype_acceptance.v1", "decision": "accepted"}
    source = tmp_path / "demo"
    history = source / "ui_revisions"
    history.mkdir(parents=True)
    (source / "webui.json").write_text(json.dumps(candidate), encoding="utf-8")
    revision = history / "005.json"
    snapshot = {"scenario_id": "demo", "revision": "005", "after_webui": webui}
    revision.write_text(json.dumps(snapshot), encoding="utf-8")
    workflow = SimpleNamespace(state_dir=tmp_path / "state", project_root=lambda *_: source,
                               lifecycle_state=lambda *_: {"prototype": {}})
    assert accepted_automation_form_contract(workflow, "scenario", "demo", acceptance, source) == plan
    revision.write_text(json.dumps({**snapshot, "after_webui": candidate}), encoding="utf-8")
    with pytest.raises(ValueError, match="exact accepted Prototype WebUI"):
        accepted_automation_form_contract(workflow, "scenario", "demo", acceptance, source)


def test_effectful_opener_never_becomes_a_browser_probe(accepted_form):
    webui, acceptance, _, _, _ = accepted_form
    webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["actions"].append(
        {"on": "click:create", "type": "callSkill", "target": "demo.write"})
    acceptance["webui_digest"] = prototype_webui_digest(webui)
    plan = compile_form_contract(webui, scenario_id="demo", acceptance=acceptance)
    assert len(plan["forms"]) == 1
    assert plan["forms"][0]["browser"] is None


def test_form_requires_an_explicit_named_enter_target(accepted_form):
    _, _, plan, candidate, form = accepted_form
    form["inputs"]["buttons"] = [{"id": "save"}]
    with pytest.raises(ValueError, match="interaction.submit.defaultAction"):
        form_browser_checks(plan, candidate)
    form["interaction"]["submit"]["defaultAction"] = "save"
    assert form_browser_checks(plan, candidate)


def test_worker_includes_the_admitted_rule_in_the_actual_adaptive_packet(tmp_path, accepted_form):
    webui, acceptance, plan, _, _ = accepted_form
    workspace = tmp_path / "workspace"
    source = workspace / "scenarios" / "demo"
    source.mkdir(parents=True)
    (source / "webui.json").write_text(json.dumps(webui), encoding="utf-8")
    worker = LocalSkillFactoryWorker(state_dir=tmp_path / "state", repo_root=Path(__file__).resolve().parents[1],
                                    dev_skills_root=tmp_path / "skills", dev_scenarios_root=tmp_path / "scenarios")
    assignment = {
        "task_id": "task.form-contract", "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {"artifacts": {
            "implementation_brief": "Implement the accepted prototype.", "context_strategy": "adaptive",
            "prototype_acceptance": {"decision": "accepted", **acceptance}, ARTIFACT_KEY: plan,
        }},
    }
    packet = worker._build_packet(assignment, workspace, tmp_path / "input")
    assert packet[ARTIFACT_KEY] == plan
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "Required Automation form contract" in prompt
    assert "Declare initial focus" in prompt
    assert plan["contract_id"] in prompt
