from __future__ import annotations

import copy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.domain.artifact_release import canonical_payload_digest as digest
from adaos.services.applications.operation_activity import activity_snapshot
from adaos.services.builder.automation_sources import capture_automation_sources
from adaos.services.builder.data_modes import normalize_binding_state, put_profile, select_profile
from adaos.services.builder.workspace_owner_bindings import (
    bind_workspace_observations, selected_observation_profile,
)
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.skill_factory_sources import materialize_source_snapshot
from adaos.services.ui_widget_inputs import flatten_widgets

from adaos.e2e.composable_workspace_owner import SCOPE, setup_reference as _setup_reference

FIXTURES = Path(__file__).parent / "fixtures/composable_workspaces"


def setup_reference(tmp_path, name="builder"):
    return _setup_reference(FIXTURES, tmp_path, name)


def find_widget(webui, identity):
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    return next(row for row in flatten_widgets(page["widgets"]) if row["id"] == identity)


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_ordinary_automation_source_replaces_only_exact_owner_observation_and_preserves_semantic_source(tmp_path, name):
    publication, acceptance, profile, state, store, operation, surface = setup_reference(tmp_path, name)
    before = copy.deepcopy(publication)
    # The real Automation capture path consumes the admitted local profile;
    # the source owner is isolated, and its normal accepted publication port
    # supplies the same immutable compiler result.
    workflow = SimpleNamespace(_committed_prototype_publication=lambda *_: publication)
    source = tmp_path / "dev-source"; source.mkdir()
    (source / "webui.json").write_text(json.dumps(publication["compiled"]["webui"]), encoding="utf-8")
    reference = capture_automation_sources(workflow=workflow, object_type="scenario", object_id=f"{name}_reference",
        acceptance=acceptance, state_dir=state, artifacts=[("scenario", f"{name}_reference", source)],
        attachments=[], created_at="2026-12-10T00:00:00Z", observation_profile=profile, observation_scope=SCOPE)
    target = tmp_path / "worker-source"
    materialize_source_snapshot(state_dir=state, reference=reference, workspace=target)
    root = target / "scenarios" / f"{name}_reference"
    webui = json.loads((root / "webui.json").read_text(encoding="utf-8"))
    receipt = json.loads((root / "workspace.owner-bindings.json").read_text(encoding="utf-8"))
    assert json.loads((root / "semantic.webui.json").read_text(encoding="utf-8")) == before["document"]
    assert publication == before
    widget = find_widget(webui, surface["id"])
    assert widget["dataSource"] == {"kind":"stream", "receiver":"applications.operation_activity", "scope":"node", "nodeId":SCOPE.node_id,
                                    "params":{"application_id":operation.application_id}}
    assert widget["inputs"]["observedTaskId"] == operation.operation_id and widget["inputs"]["observationOnly"] is True
    assert not widget.get("actions")
    for other in before["document"]["capability_surfaces"]:
        if other["id"] != surface["id"] and other["capability_ref"] != "ui.list":
            assert find_widget(webui, other["id"]) == find_widget(before["compiled"]["webui"], other["id"])
    assert receipt["bindings"][0]["observed_identity"] == operation.operation_id
    assert receipt["bindings"][0]["owner_effects"] == []
    assert store.get_operation(operation.operation_id) == operation
    # Independent owner journal transition: the UI source keeps its exact
    # identity; observation changes only when the actual owner updates it.
    updated = store.save_operation(replace(operation, revision=2, status="failed", result={"error":{"message":"fixture preflight failed"}}),expected_revision=1)
    rows = activity_snapshot(state, operation.application_id, SCOPE.webspace_id)["items"]
    assert [(row["task"]["id"], row["task"]["status"], row["task"]["revision"]) for row in rows] == [(operation.operation_id,"failed",2)]
    assert store.get_operation(operation.operation_id) == updated
    assert activity_snapshot(state, operation.application_id, "other-desktop")["items"] == rows
    assert activity_snapshot(state, "other-application", SCOPE.webspace_id)["items"] == []
    assert widget["inputs"]["observedTaskId"] == updated.operation_id


@pytest.mark.parametrize("fault", ["actor", "subnet", "node", "space", "application", "surface", "mapping", "write"])
def test_workspace_observation_refuses_scope_or_contract_mismatch(tmp_path, fault):
    publication, acceptance, profile, state, store, operation, _ = setup_reference(tmp_path)
    profile = copy.deepcopy(profile)
    scope = SCOPE
    binding = profile["workspace_observation_bindings"][0]
    if fault == "actor": scope = replace(scope, actor_ref="user:unrelated")
    elif fault == "subnet": scope = replace(scope, subnet_ref="subnet:other")
    elif fault == "node": binding["node_id"] = "unrelated-node"
    elif fault == "space": binding["webspace_id"] = "other-desktop"
    elif fault == "application": binding["application_id"] = "other-application"
    elif fault == "surface": binding["expected_surface_digest"] = "sha256:" + "0"*64
    elif fault == "mapping": profile["implementation_mappings"][0]["implementation_ref"] = "application-operation:unrelated"
    else: profile["write_policy"] = "sandbox"
    with pytest.raises(ValueError):
        bind_workspace_observations(publication, acceptance=acceptance, profile=profile, state_dir=state, scope=scope)
    assert store.get_operation(operation.operation_id) == operation


def test_changed_selected_binding_needs_fresh_exact_confirmation(tmp_path):
    publication, _, profile, *_ = setup_reference(tmp_path)
    key = publication["seed"]["project_ref"]
    state = put_profile(normalize_binding_state({}, project_ref=key), profile)
    state = select_profile(state, profile["profile_id"], phase="prototype", confirmed=True)
    restored = normalize_binding_state(state, project_ref=key)
    assert selected_observation_profile({"data_binding": restored}) == profile
    changed = copy.deepcopy(profile)
    changed["workspace_observation_bindings"][0]["operation_id"] = "applifecycle." + "2"*32
    state = put_profile(state, changed)
    assert "selected_observation_profile_digest" not in state
    with pytest.raises(BuilderWorkflowError, match="confirm the exact changed"):
        selected_observation_profile({"data_binding": normalize_binding_state(state, project_ref=key)})
    with pytest.raises(ValueError, match="explicit confirmation"):
        select_profile(state, profile["profile_id"], phase="automation", confirmed=False)


@pytest.mark.parametrize("fault", [None, "receipt", "receipt_missing", "semantic", "source", "task", "actions"])
def test_worker_validates_sealed_observation_before_mutable_dev_sync_even_on_recovery(tmp_path, fault):
    from adaos.services.skill_factory_worker import LocalSkillFactoryWorker

    publication, acceptance, profile, state, store, operation, surface = setup_reference(tmp_path)
    workflow = SimpleNamespace(_committed_prototype_publication=lambda *_: publication)
    name = "builder_reference"
    source = tmp_path / "dev/scenarios" / name; source.mkdir(parents=True)
    original = json.dumps(publication["compiled"]["webui"])
    (source / "webui.json").write_text(original, encoding="utf-8")
    reference = capture_automation_sources(workflow=workflow, object_type="scenario", object_id=name,
        acceptance=acceptance, state_dir=state, artifacts=[("scenario", name, source)], attachments=[],
        created_at="2026-12-10T00:00:00Z", observation_profile=profile, observation_scope=SCOPE)
    target = tmp_path / "worker-source"
    materialize_source_snapshot(state_dir=state, reference=reference, workspace=target)
    candidate = target / "scenarios" / name
    assignment = {"target": {"type": "scenario", "id": name}, "forge": {"source_snapshot": reference}}
    worker = LocalSkillFactoryWorker(state_dir=state, repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev/skills", dev_scenarios_root=source.parent)
    assert worker._verify_workspace_observation_sources(assignment, target) == [f"scenarios/{name}/workspace.owner-bindings.json"]
    receipt_path = candidate / "workspace.owner-bindings.json"
    if fault == "receipt":
        forged = json.loads(receipt_path.read_text(encoding="utf-8"))
        forged.pop("digest")
        forged["bindings"][0]["owner_address"]["application_id"] = "unrelated"
        forged["digest"] = digest(forged)
        receipt_path.write_text(json.dumps(forged), encoding="utf-8")
    elif fault == "receipt_missing": receipt_path.unlink()
    elif fault == "semantic": (candidate / "semantic.webui.json").write_text("{}", encoding="utf-8")
    elif fault:
        webui_path = candidate / "webui.json"
        payload = json.loads(webui_path.read_text(encoding="utf-8"))
        widget = find_widget(payload, surface["id"])
        if fault == "source": widget["dataSource"]["receiver"] = "other.read"
        elif fault == "task": widget["inputs"]["observedTaskId"] = "other-operation"
        elif fault == "actions": widget["actions"] = [{"on": "cancel", "type": "callSkill", "target": "fixture.cancel"}]
        webui_path.write_text(json.dumps(payload), encoding="utf-8")
    if fault:
        with pytest.raises(BuilderWorkflowError, match="[Ww]orkspace observation"):
            worker._sync_artifacts(assignment, target)
        assert (source / "webui.json").read_text(encoding="utf-8") == original
        assert not (source / "workspace.owner-bindings.json").exists()
    else:
        worker._sync_artifacts(assignment, target)
        assert (source / "workspace.owner-bindings.json").is_file()
        assert find_widget(json.loads((source / "webui.json").read_text(encoding="utf-8")), surface["id"])["inputs"]["observationOnly"] is True
        # A repaired DEV base keeps the reviewed owner binding even when the
        # owner advances separately; only its observation data is expected to change.
        store.save_operation(replace(operation, revision=2, status="failed"), expected_revision=1)
        retained = capture_automation_sources(workflow=workflow, object_type="scenario", object_id=name,
            acceptance=acceptance, state_dir=state, artifacts=[("scenario", name, source)], attachments=[],
            created_at="2026-12-10T00:00:01Z", observation_profile=profile, observation_scope=SCOPE,
            preserve_materialized_source=True)
        assert retained["digest"]
        current = json.loads((source / "webui.json").read_text(encoding="utf-8"))
        find_widget(current, surface["id"])["inputs"]["observedTaskId"] = "wrong"
        (source / "webui.json").write_text(json.dumps(current), encoding="utf-8")
        with pytest.raises(BuilderWorkflowError, match="owner port changed"):
            capture_automation_sources(workflow=workflow, object_type="scenario", object_id=name,
                acceptance=acceptance, state_dir=state, artifacts=[("scenario", name, source)], attachments=[],
                created_at="2026-12-10T00:00:02Z", observation_profile=profile, observation_scope=SCOPE,
                preserve_materialized_source=True)


def decision_reference(*, preview_fixture=False):
    from adaos.services.agent_context import get_ctx
    from adaos.services import conversation_interactions as interactions
    from adaos.services.pending_action_projection import project_pending_action_from_store, task_review_reference
    from adaos.e2e.composable_workspace_owner import setup_decision_reference
    ctx = get_ctx()
    ctx.config = SimpleNamespace(node_id=SCOPE.node_id,subnet_id=SCOPE.subnet_ref.removeprefix("subnet:"))
    state = Path(ctx.paths.state_dir())
    interaction = interactions.create_interaction(interaction_id="interaction.review.port",conversation_id="conversation.review.port",
        owner="builder.semantic_options",prompt="Review the exact result?",
        input_spec={"kind":"choice","choices":[{"value":"accept","label":"Accept"}]},
        actions=[{"action_id":"accept","label":"Accept","value":"accept","risk":"read","command":"fixture.accept",
                  "confirmation_required":False,"principal_scope":[SCOPE.actor_ref],
                  "target_ref":{"kind":"artifact","id":"exact-reviewed"}}],
        metadata={"reply_webspace_id":SCOPE.webspace_id})
    presentation=interactions.negotiate_presentation(interaction,interactions.standard_capability_profile("web"))
    address=task_review_reference(project_pending_action_from_store(interaction["interaction_id"],principal={"actor_id":SCOPE.actor_ref}))["address"]
    return (*setup_decision_reference(FIXTURES,state,address,SCOPE,preview_fixture=preview_fixture),state,interaction,presentation)


@pytest.mark.parametrize("fault", [None,"node","subnet","scope","actor","address","mapping","stale","wrong_fixture","token"])
def test_exact_decision_binding_is_reviewed_immutable_tokenless(tmp_path, fault):
    from adaos.services import conversation_interactions as interactions, conversation_store
    from adaos.services.builder.workspace_owner_bindings import decision_observation_data_source
    publication,acceptance,profile,surface,state,interaction,presentation=decision_reference()
    before=copy.deepcopy(publication)
    scope=SCOPE
    binding=profile["workspace_observation_bindings"][0]
    if fault=="node":
        scope=replace(scope,node_id="other-node")
        binding["node_id"]=scope.node_id
    elif fault=="subnet": scope=replace(scope,subnet_ref="subnet:other")
    elif fault=="scope": binding["webspace_id"]="other-desktop"
    elif fault=="actor": scope=replace(scope,actor_ref="user:unrelated")
    elif fault=="address": binding["decision_address"]["plan_digest"]="sha256:"+"f"*64
    elif fault=="mapping": profile["implementation_mappings"][0]["implementation_ref"]="pending-action:unrelated"
    elif fault=="stale":
        interactions.transition_interaction(interaction["interaction_id"],"cancel",expected_generation=interaction["generation"],reason="fixture superseded")
    elif fault=="wrong_fixture":
        operation=next(row for row in publication["document"]["capability_surfaces"] if row["id"]=="pm-operation")
        binding.update(surface_ref="surface:pm-operation",expected_surface_digest=digest(operation))
        profile["implementation_mappings"][0]["logical_ref"]=binding["surface_ref"]
    elif fault=="token": binding["decision_address"]["token"]="not-an-address"
    before_interaction=conversation_store.get_interaction(interaction["interaction_id"])
    if fault:
        with pytest.raises(ValueError):
            bind_workspace_observations(publication,acceptance=acceptance,profile=profile,state_dir=state,scope=scope)
    else:
        bound=bind_workspace_observations(publication,acceptance=acceptance,profile=profile,state_dir=state,scope=scope)
        receipt=bound["receipt"]["bindings"][0]
        port=find_widget(bound["webui"],surface["id"])
        assert port["dataSource"]==decision_observation_data_source(receipt["owner_address"])
        assert port["inputs"]=={"taskKey":"task"} and not port.get("actions")
        assert receipt["owner_address"]["decision_address"]==binding["decision_address"]
        assert receipt["owner_effects"]==[] and receipt["observed_identity"]==interaction["interaction_id"]
        assert "token" not in json.dumps(bound["receipt"])
        for row in publication["document"]["capability_surfaces"]:
            if row["id"]!=surface["id"]:
                assert find_widget(bound["webui"],row["id"])==find_widget(before["compiled"]["webui"],row["id"])
    assert publication==before
    assert conversation_store.get_interaction(interaction["interaction_id"])==before_interaction


def test_exact_decision_worker_retains_settled_address_on_repair_and_refuses_forged_retarget(tmp_path):
    from adaos.services import conversation_interactions as interactions, conversation_store
    from adaos.services.skill_factory_worker import LocalSkillFactoryWorker
    publication,acceptance,profile,surface,state,interaction,presentation=decision_reference()
    workflow=SimpleNamespace(_committed_prototype_publication=lambda *_:publication)
    source=tmp_path/"dev/scenarios/pm_reference";source.mkdir(parents=True)
    (source/"webui.json").write_text(json.dumps(publication["compiled"]["webui"]),encoding="utf-8")
    args=dict(workflow=workflow,object_type="scenario",object_id=source.name,
        acceptance=acceptance,state_dir=state,artifacts=[("scenario",source.name,source)],attachments=[],
        created_at="2026-12-10T00:00:00Z",observation_profile=profile,observation_scope=SCOPE)
    reference=capture_automation_sources(**args)
    workspace=tmp_path/"worker"
    materialize_source_snapshot(state_dir=state,reference=reference,workspace=workspace)
    worker=LocalSkillFactoryWorker(state_dir=state,repo_root=tmp_path,dev_skills_root=tmp_path/"dev/skills",dev_scenarios_root=source.parent)
    assignment={"target":{"type":"scenario","id":source.name},"forge":{"source_snapshot":reference}}
    worker._sync_artifacts(assignment,workspace)
    receipt=(source/"workspace.owner-bindings.json").read_bytes()
    accepted=interactions.submit_action_token(presentation["actions"][0]["token"],actor_id=SCOPE.actor_ref,idempotency_key="fixture:reviewed-port")
    claimed=conversation_store.claim_interaction_dispatch(accepted["response"]["response_id"],lease_owner="worker:fixture")
    conversation_store.complete_interaction_dispatch(claimed["dispatch_id"],lease_owner="worker:fixture",status="succeeded",outcome={"fixture":True})
    with pytest.raises(BuilderWorkflowError,match="not currently reviewable"):
        capture_automation_sources(**args)
    preserved=capture_automation_sources(**args,preserve_materialized_source=True)
    assert preserved["digest"] and (source/"workspace.owner-bindings.json").read_bytes()==receipt
    port_path=workspace/"scenarios"/source.name/"webui.json"
    candidate=json.loads(port_path.read_text(encoding="utf-8"))
    find_widget(candidate,surface["id"])["dataSource"]["params"]["address"]="{}"
    port_path.write_text(json.dumps(candidate),encoding="utf-8")
    with pytest.raises(BuilderWorkflowError,match="owner port changed"):
        worker._sync_artifacts(assignment,workspace)
    original=json.loads((source/"webui.json").read_text(encoding="utf-8"))
    assert find_widget(original,surface["id"])!=find_widget(candidate,surface["id"])
    assert (source/"workspace.owner-bindings.json").read_bytes()==receipt


def test_decision_profile_uses_exact_existing_address_abi():
    from importlib.resources import files
    profile=json.loads(files("adaos.abi").joinpath("builder.binding_profile.v1.schema.json").read_text(encoding="utf-8"))
    action=json.loads(files("adaos.abi").joinpath("ui.task_next_action.v1.schema.json").read_text(encoding="utf-8"))
    assert profile["$defs"]["pendingActionAddress"]==action["$defs"]["pendingActionAddress"]

@pytest.fixture
def preview_owner(monkeypatch,tmp_path):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.workspaces import index

    access=PersonalizationAccessService(PersonalizationAccessStore(tmp_path/"preview-access.json"),owner=SubjectRef("user","owner"))
    policy=DesktopAccessService(access,subnet_id="local")
    monkeypatch.setattr("adaos.services.desktop_access.DesktopAccessService",lambda:policy)
    monkeypatch.setattr(index,"workspace_exists",lambda space:space in {"desktop","desktop-dev"})
    address={"schema":"adaos.ui.workspace_preview.v1","status":"ready","source_webspace_id":"desktop","operation_id":"preview-exact-1",
        "destination":{"schema":"adaos.navigation.destination.v1","intent":"webspace.open","zone":"lo","subnet_id":"local",
                       "webspace_id":"desktop-dev","space_kind":"development","expected_scenario_id":"translated-app",
                       "expected_revision":"002","expected_ui_digest":"sha256:"+"a"*64,"preview_stage":"prototype"}}
    current={"address":copy.deepcopy(address)}
    monkeypatch.setattr(BuilderWorkbenchService,"from_context",classmethod(lambda cls:cls(state_dir=tmp_path/"owner-state")))
    monkeypatch.setattr(BuilderWorkbenchService,"preview_inspection",lambda self,source,scenario:copy.deepcopy(current["address"]))
    return address,current


@pytest.mark.parametrize("fault",[None,"revision","digest","operation","source","node","logical_schema","not_ready","raw_url"])
def test_mixed_preview_decision_binding_is_exact_no_retarget(tmp_path,preview_owner,fault):
    from adaos.e2e.composable_workspace_owner import add_preview_binding
    from adaos.services.builder.workspace_owner_bindings import preview_observation_data_source
    publication,acceptance,profile,_,state,interaction,_=decision_reference(preview_fixture=True)
    expected,current=preview_owner
    profile=add_preview_binding(publication,profile,copy.deepcopy(expected),SCOPE)
    binding=profile["workspace_observation_bindings"][-1]
    before=copy.deepcopy(publication)
    if fault=="revision": current["address"]["destination"]["expected_revision"]="003"
    elif fault=="digest": binding["preview_address"]["destination"]["expected_ui_digest"]="sha256:"+"f"*64
    elif fault=="operation": current["address"]["operation_id"]="different-operation"
    elif fault=="source": binding["preview_address"]["source_webspace_id"]="other-desktop"
    elif fault=="node": binding["node_id"]="different-node"
    elif fault=="logical_schema": profile["logical_schema_ref"]="adaos.ui.task_progress.v1"
    elif fault=="not_ready": current["address"]={"schema":"adaos.ui.workspace_preview.v1","source_webspace_id":"desktop","status":"preparing"}
    elif fault=="raw_url": binding["preview_address"]["url"]="https://example.invalid"
    if fault:
        with pytest.raises(ValueError):
            bind_workspace_observations(publication,acceptance=acceptance,profile=profile,state_dir=state,scope=SCOPE)
    else:
        actual=bind_workspace_observations(publication,acceptance=acceptance,profile=profile,state_dir=state,scope=SCOPE)
        receipt=actual["receipt"]
        owner=receipt["bindings"][-1]
        assert owner["owner_address"]["preview_address"]==expected
        assert owner["observed_identity"]==expected["operation_id"] and owner["observed_revision"]=="002"
        widget=find_widget(actual["webui"],"pm-preview-slot")
        assert widget["type"]=="visual.workspacePreview" and not widget.get("actions")
        assert widget["dataSource"]==preview_observation_data_source(owner["owner_address"])
        assert widget["inputs"]==find_widget(before["compiled"]["webui"],"pm-preview-slot")["inputs"]
        assert receipt["bindings"][0]["observed_identity"]==interaction["interaction_id"]
        # Retaining the already reviewed source does not silently retarget the
        # Preview after its independent owner selects another revision.
        current["address"]["destination"]["expected_revision"]="003"
        retained=bind_workspace_observations(publication,acceptance=acceptance,profile=profile,state_dir=state,scope=SCOPE,retain_existing=True)
        assert retained["webui"]==actual["webui"]
        assert retained["receipt"]["bindings"][-1]["observed_revision"] is None
    assert publication==before
