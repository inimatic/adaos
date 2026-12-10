"""Isolated live Core/Yjs witness for exact inline workspace Preview.

The parent is a small ordinary WebUI host, not the installed Builder product.
The target is the retained model-free compiled Builder reference. Actual
Preview source history, topology, owner materialization, rebuild receipt,
review endpoint and Yjs ingress are used. Only the host's read projection is
pinned by the fixture so an independent owner revision change is observable.
No remote model, installation, production state or publication is accessed.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import io
import ipaddress
import json
import os
import shutil
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from zipfile import ZipFile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--runtime-dir", required=True, type=Path)
parser.add_argument("--port", required=True, type=int)
parser.add_argument("--client-origin", required=True)
parser.add_argument("--browser-runtime-port", required=True, type=int, choices=(8777, 8778),
                    help="Logical admitted local authority exposed only through the isolated browser proxy")
parser.add_argument("--builder-packages-dir", type=Path,
                    help="Optional exact local package closures from qualify_builder_workbench_packages.py")
parser.add_argument("--decision-witness", action="store_true",
                    help="Expose an actual local semantic-option owner decision and a stale address")
parser.add_argument("--bound-decision-witness", action="store_true",
                    help="Render the exact Automation-derived PM decision port through its production scoped read")
parser.add_argument("--bound-preview-witness", action="store_true",
                    help="Compose the exact materialized Preview with the PM operation and decision owner ports")
parser.add_argument("--native-case-dir", type=Path,
                    help="Retained actual native primary and completed managed follow-up directory")
parser.add_argument("--native-authority-case-dir", type=Path,
                    help="Retained actual native v1 Core-owned publication and source")
parser.add_argument("--native-case", choices=("builder", "pm"))
args = parser.parse_args()
if args.bound_preview_witness:
    args.bound_decision_witness = True
if args.bound_decision_witness:
    args.decision_witness = True
    if args.native_case:
        parser.error("Bound decision witness is a separate PM Desktop")
if args.port in (8777, 8778, 3030):
    parser.error("Do not listen on the developer runtime/Client ports")
if (bool(args.native_case_dir or args.native_authority_case_dir) != bool(args.native_case)
        or (args.native_case_dir and args.native_authority_case_dir)
        or (args.builder_packages_dir and (args.native_case or args.decision_witness))):
    parser.error("Native/decision witness options belong to the separate ordinary host")
base = args.runtime_dir.resolve()
if base.exists() and any(base.iterdir()):
    parser.error("Use a new isolated runtime directory")
base.mkdir(parents=True, exist_ok=True)
if args.native_authority_case_dir:
    authority_case_dir=args.native_authority_case_dir.resolve()
    # Transport the exact isolated immutable authority records into a new
    # stand. No synthetic revision file or generated DEV mirror is created.
    # A copied owner materialization still has to be read and proved by Core.
    assert ".tmp" in authority_case_dir.parts or "tmp" in authority_case_dir.parts
    # The workflow head also retains exact external Change/Run journal refs.
    # Keep that complete task-owned authority directory, not just its index.
    shutil.copytree(authority_case_dir / "authority-state/builder", base / "state/builder")
TOKEN = "fixture-workspace-preview"
SUBNET = "cw-preview-subnet"
SCENARIO = "cw_native_" + args.native_case if args.native_case else "builder_reference"
HOST = "builder" if args.builder_packages_dir else "pm_reference" if args.bound_decision_witness else "cw_preview_host"
# The installed-source witness must not inherit a developer's model, proxy,
# Root or remote-registry credentials. No outbound service is necessary.
for key in ("ADAOS_ROOT_TOKEN", "ADAOS_ROOT_LLM_TOKEN", "ADAOS_LLM_ROOT_TOKEN", "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY", "ADAOS_AI_BRIDGE_URL", "ADAOS_AI_BRIDGE_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(key, None)
local_api = f"http://127.0.0.1:{args.port}"
os.environ.update(ADAOS_BASE_DIR=str(base), ADAOS_TOKEN=TOKEN, ADAOS_CREDENTIAL_VAULT_BACKEND="file",
                  ENV_TYPE="dev", ADAOS_ZONE_ID="lo", ADAOS_SUBNET_ID=SUBNET, ADAOS_TESTING="1",
                  ADAOS_RUNTIME_TRANSITION_ROLE="active", ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED="1",
                  ADAOS_API_BASE=local_api, ADAOS_ROOT_LLM_BASE_URL=local_api, ADAOS_LLM_ROOT_BASE_URL=local_api,
                  PIP_NO_INDEX="1", UV_OFFLINE="1", NO_PROXY="127.0.0.1,localhost")
def loopback(value):
    if value is None or value in {"localhost", "", b"localhost"}:
        return True
    try: return ipaddress.ip_address(value).is_loopback
    except ValueError: return False

_connect, _connect_ex, _getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo
def local_connect(sock, address):
    if isinstance(address, tuple) and not loopback(address[0]):
        raise OSError("isolated workspace stand forbids outbound sockets")
    return _connect(sock, address)
def local_connect_ex(sock, address):
    if isinstance(address, tuple) and not loopback(address[0]):
        raise OSError("isolated workspace stand forbids outbound sockets")
    return _connect_ex(sock, address)
def local_getaddrinfo(host, *rest, **keywords):
    if not loopback(host): raise OSError("isolated workspace stand forbids outbound DNS")
    return _getaddrinfo(host, *rest, **keywords)
socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = local_connect, local_connect_ex, local_getaddrinfo
from adaos.apps.bootstrap import init_ctx
from adaos.services.settings import Settings
ctx = init_ctx(Settings(base_dir=base, env_type="dev", profile="test", owner_id="cw-preview-owner", subnet_id=SUBNET,
                        skills_monorepo_url=None, scenarios_monorepo_url=None,
                        api_base=f"http://127.0.0.1:{args.port}", app_base=args.client_origin))
assert Path(ctx.paths.state_dir()).is_relative_to(base)
from adaos.services.node_config import NodeConfig, RootSettings, RootLlmSettings, save_config
save_config(NodeConfig(node_id="cw-preview-node", subnet_id=SUBNET, role="hub", token=TOKEN,
    root_settings=RootSettings(base_url=local_api, llm=RootLlmSettings(allow_nlu_teacher=False))), ctx=ctx)
from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from adaos.apps.api import node_api, personalization, builder
from adaos.apps.api.auth import require_token
from adaos.services.workspaces import index
from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW
from adaos.services.builder.workbench import BuilderWorkbenchService, _on_builder_preview_webspace_reloaded
from adaos.services.scenario import webspace_runtime
from adaos.services.yjs import gateway_ws as gateway
from adaos.services.ui_capabilities import validate_webui_capabilities

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces"

def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def scenario(root, identity, webui):
    source = Path(root) / identity
    source.mkdir(parents=True, exist_ok=True)
    (source / "scenario.yaml").write_text(f"id: {identity}\nname: {identity}\ntitle: {identity}\ntype: desktop\nversion: 0.1.0\nui:\n  manifest: webui.json\ndepends: []\n", encoding="utf-8")
    admission=validate_webui_capabilities(webui)
    if not admission["ok"]: raise ValueError(json.dumps(admission["findings"],ensure_ascii=False))
    write_json(source / "webui.json", webui)
    return source


def plain_page(identity, widgets):
    return {"schema":"adaos.webui.v1", "ui":{"application":{"desktop":{"pageSchema":{
        "id": identity, "title": identity,
        "layout":{"version":2,"pattern":"document","contentWidth":"fluid","scroll":"regions","regions":[{
            "id":"main","role":"main","priority":100,"scroll":"region","size":{"grow":1},"presentation":{"wide":"pane","compact":"stack"}}]},
        "widgets":widgets}}}}}


reference = json.loads((FIXTURES / "builder.compiled.webui.json").read_text(encoding="utf-8"))
native_primary = None
native_assets = None
authority_projection = None
authority_source_proof = None
if args.native_case_dir:
    case_dir = args.native_case_dir.resolve()
    managed = case_dir / "managed-scenarios" / SCENARIO
    primary = json.loads((case_dir / "compiled.json").read_text(encoding="utf-8"))
    transaction = json.loads((case_dir / "followup-transaction.json").read_text(encoding="utf-8"))
    assert transaction["revision"] == "002"
    assert (managed / "ui_revisions/current.txt").read_text(encoding="utf-8").strip() == "002"
    native_primary = primary["webui"]
    reference = json.loads((managed / "webui.json").read_text(encoding="utf-8"))
    native_assets = managed / "assets/i18n"
if args.native_authority_case_dir:
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.generation_authoring import generation_publication_projection
    retained=json.loads((authority_case_dir / "authority-projection.json").read_text(encoding="utf-8"))
    target_source=Path(ctx.paths.dev_scenarios_dir()) / SCENARIO
    shutil.copytree(authority_case_dir / "authority-scenarios" / SCENARIO,target_source)
    authority_workflow=BuilderWorkflowService(Path(ctx.paths.dev_skills_dir()),Path(ctx.paths.dev_scenarios_dir()),
        state_dir=Path(ctx.paths.state_dir()))
    authority_projection=generation_publication_projection(authority_workflow,publication_ref=retained["publication_ref"])
    assert authority_projection==retained and authority_projection["is_current"]
    assert not (target_source / "ui_revisions/current.txt").exists()
    reference=authority_projection["webui"]
    assert json.loads((target_source / "webui.json").read_text(encoding="utf-8"))!=reference
    revision_sources={authority_projection["revision"]:reference}
    # The immutable authored bytes and stage-enriched runtime WebUI have
    # intentionally distinct digests. Prove history resolution and derive the
    # expected presentation overlay independently; never equate the two hashes.
    from adaos.sdk.builder.prototype import read_revision
    from adaos.services.resources.prototype import prototype_webui_digest
    revision = authority_projection["revision"]
    retained_revision = read_revision("scenario", SCENARIO, revision)
    assert retained_revision["publication_ref"] == authority_projection["publication_ref"]
    assert retained_revision["after_webui"] == reference
    assert prototype_webui_digest(reference) == authority_projection["webui_digest"]
    enriched = copy.deepcopy(reference)
    application = enriched["ui"]["application"]
    page = application["desktop"]["pageSchema"]
    assert page["widgets"], "Qualification needs an actual nonempty authored composition"
    page["title"] = f"proto:{revision} " + str(page.get("title") or SCENARIO).strip()
    markers = {"releaseStage":"ALPHA","releaseStageSource":"builder_materialization",
               "materialization":{"stage":"prototype","revision":revision,"sourceSpace":"dev"}}
    page["_adaos"] = {**(page.get("_adaos") or {}), **markers}
    for modal in (application.get("modals") or {}).values():
        owner = (modal.get("_adaos") or {}).get("component")
        if not owner or owner == {"type":"scenario","id":SCENARIO}:
            modal["_adaos"] = {**(modal.get("_adaos") or {}), **markers}
    authority_source_proof = {key:authority_projection[key] for key in
        ("publication_ref","project_ref","revision","is_current","semantic_digest","webui_digest")}
    authority_source_proof["materialized_ui_digest"] = prototype_webui_digest(enriched)
    write_json(base / "authority-source-proof.json", authority_source_proof)
else:
    target_source = scenario(ctx.paths.dev_scenarios_dir(), SCENARIO, reference)
    if native_assets:
        for locale in ("en", "ru"):
            write_json(target_source / f"assets/i18n/{locale}.json", json.loads((native_assets / f"{locale}.json").read_text(encoding="utf-8")))
    changed = plain_page(SCENARIO,[{"id":"different-revision-only","type":"static.markdown","area":"main","inputs":{"markdown":"This is the independently selected newer revision."}}])
    revision_sources = {"002":reference, "003":changed}
    if native_primary is not None: revision_sources["001"] = native_primary
    for revision, webui in revision_sources.items():
        write_json(target_source / "ui_revisions" / (revision + ".json"), {"schema":"adaos.builder.ui_revision.v1",
            "scenario_id":SCENARIO,"revision":revision,"after_webui":webui})
    (target_source / "ui_revisions/current.txt").write_text("002\n", encoding="utf-8")
host_webui = plain_page(HOST,[{"id":"host-title","type":"static.markdown","area":"main","inputs":{"markdown":"# Isolated exact Preview witness"}},
    {"id":"host-preview","type":"visual.workspacePreview","area":"main","inputs":{"minHeight":640},
     "dataSource":{"kind":"api","url":"/fixture/preview-observation","method":"GET","cacheTtlMs":0}}])
if args.decision_witness:
    for kind in ("stale", "current"):
        host_webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"].append({
            "id":"host-decision-"+kind, "type":"feedback.taskProgress","area":"main",
            "title": "Retained outdated decision" if kind=="stale" else "Exact current owner decision",
            "inputs":{"taskKey":"task"}, "dataSource":{"kind":"api","url":"/fixture/decision-observation/"+kind,
                "method":"GET","cacheTtlMs":0}})
if not args.builder_packages_dir and not args.bound_decision_witness:
    scenario(ctx.paths.scenarios_workspace_dir(), HOST, host_webui)
index.ensure_workspace("desktop")
index.set_workspace_manifest("desktop",home_scenario=HOST)
service = BuilderWorkbenchService.from_context()
relation, _ = service.relationships.ensure("desktop",purpose=BUILDER_PROJECT_PREVIEW,scenario_id=SCENARIO)
preview = relation.target_webspace_id
index.ensure_workspace(preview)
index.set_workspace_manifest(preview,kind="dev",source_mode="dev",home_scenario=SCENARIO)
ctx.bus.subscribe("builder.preview.materialized", _on_builder_preview_webspace_reloaded)
advertised = {}
receipts = []


class DecisionWitness:
    """A real, isolated semantic-option transaction owner, not a fake effect.

    Candidate alternatives are model-free and frozen against the same exact
    semantic source. The production presentation, response, dispatch and
    semantic option executor commit a chosen local inspection default. The
    unused/stale address contains neither token nor command.
    """
    identity = "cw_decision_options"
    ref = "surface:editions"
    actor = "user:cw-preview-owner"
    def __init__(self):
        from adaos.services import conversation_interactions as interactions, conversation_store
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype
        from adaos.services.builder.workflow import BuilderWorkflowService
        from adaos.services.builder.semantic_graph import SemanticGraphService, INSPECTION_PROPERTY, INSPECTION_SELECTION
        from adaos.services.builder.semantic_admission import SemanticAdmissionService, PROPOSAL_SCHEMA
        from adaos.services.builder.semantic_options import present_options
        from adaos.services.pending_action_projection import project_pending_action_from_store, task_review_reference
        from adaos.services.builder_context import digest
        fixture = ROOT / "tests/fixtures/composable_workspaces"
        self.before = json.loads((fixture / "builder.semantic.webui.json").read_text(encoding="utf-8"))
        brief = json.loads((fixture / "builder.brief.json").read_text(encoding="utf-8"))
        compiled = compile_semantic_prototype(self.before, brief=brief, project_ref="project:"+self.identity)
        self.root = scenario(ctx.paths.dev_scenarios_dir(), self.identity, compiled["webui"])
        write_json(self.root / "semantic.webui.json", self.before)
        write_json(self.root / "scenario.json", {"id":self.identity,"version":"0.1.0","ui":{"manifest":"webui.json"}})
        write_json(self.root / "ui_revisions/001.json", {"schema":"adaos.builder.ui_revision.v1","revision":"001",
            "scenario_id":self.identity,"after_webui":compiled["webui"]})
        (self.root / "ui_revisions/current.txt").write_text("001\n",encoding="utf-8")
        for locale, messages in compiled["locale_dictionaries"].items():
            write_json(self.root / f"assets/i18n/{locale}.json", messages)
        self.workflow = BuilderWorkflowService(Path(ctx.paths.dev_skills_dir()), Path(ctx.paths.dev_scenarios_dir()),
            state_dir=Path(ctx.paths.state_dir()))
        self.workflow.transition("scenario",self.identity,"plan_change_set",metadata={
            "change_set_id":"cw-option-choice","request":"Choose a local initial edition to inspect",
            "issues":[{"issue_id":"presentation","title":"Initial inspection","lane":"prototype",
                "acceptance_criteria":["Owner observations and every record remain unchanged."]}]})
        self.admission = SemanticAdmissionService(SemanticGraphService(self.workflow))
        self.project_ref = "scenario:"+self.identity
        self.principal = {"kind":"user","id":"cw-preview-owner","actor_id":self.actor}
        self.digest = digest
        self.ids, self.addresses, self.options, self.dispatches = {}, {}, {}, []
        proposals = [{"schema":PROPOSAL_SCHEMA,"status":"proposed","message":label,
            "ops":[{"kind":INSPECTION_SELECTION,"ref":self.ref,"value":value}]}
            for label,value in (("Inspect prior exact edition initially","artifact-old-r1"),("Start with no inspection",None))]
        profile = interactions.standard_capability_profile("web")
        for kind in ("stale","current"):
            packet = self.admission.begin(project_ref=self.project_ref, instruction="Choose between inspecting the retained old edition and starting without selection; keep current edition and owner facts unchanged.",
                source_message_id="cw-options-"+kind, write_refs=[self.ref],write_properties={self.ref:[INSPECTION_PROPERTY]},
                operation_kinds=[INSPECTION_SELECTION])
            bound = present_options(self.admission,project_ref=self.project_ref,admission_id=packet["admission_id"],
                proposals=proposals,conversation_id="cw-semantic-option-dialogue",principal_scope=[self.actor],webspace_id="desktop")
            interaction = bound["interaction"]
            interactions.negotiate_presentation(interaction,profile)
            identity = interaction["interaction_id"]
            projection = project_pending_action_from_store(identity,principal=self.principal)
            address = task_review_reference(projection)
            assert address and "action_token" not in json.dumps(address)
            self.ids[kind], self.addresses[kind], self.options[kind] = identity,address,bound["option_set"]
            if kind=="stale":
                current = conversation_store.get_interaction(identity)
                interactions.transition_interaction(identity,"cancel",expected_generation=current["generation"],reason="new reviewed option set")
        assert self.workflow.current_prototype_revision("scenario",self.identity)=="001"
        assert json.loads((self.root / "semantic.webui.json").read_text(encoding="utf-8"))==self.before
        ctx.bus.subscribe("conversation.interaction.responded",self.responded)
        write_json(base / "decision-initial.json",self.receipt())

    def materialize_bound_host(self, preview_address=None):
        from types import SimpleNamespace
        from adaos.e2e.composable_workspace_owner import setup_decision_reference, add_preview_binding
        from adaos.services.builder.workspace_owner_bindings import ObservationOwnerScope
        from adaos.services.builder.automation_sources import capture_automation_sources
        from adaos.services.skill_factory_sources import materialize_source_snapshot
        from adaos.services.skill_factory_worker import LocalSkillFactoryWorker
        from adaos.services.resources.prototype import prototype_webui_digest
        state = Path(ctx.paths.state_dir())
        scope = ObservationOwnerScope(self.actor, "subnet:"+SUBNET, "desktop", "cw-preview-node")
        publication, acceptance, profile, surface = setup_decision_reference(
            ROOT / "tests/fixtures/composable_workspaces", state, self.addresses["current"]["address"], scope,
            preview_fixture=preview_address is not None)
        from adaos.domain.application import ApplicationOperation
        from adaos.services.applications.store import ApplicationStore
        from adaos.services.applications.operation_activity import bind_operation_activity
        from adaos.services.builder.data_modes import put_profile, select_profile, normalize_binding_state
        from adaos.services.builder.workspace_owner_bindings import selected_observation_profile
        self.application_store = ApplicationStore(state)
        self.operations = {}
        for widget_id, application, operation_id, status in (
                ("pm-operation","cw-builder-demo-executor","applifecycle."+"b"*32,"applying"),
                ("pm-site-operation","cw-site-demo-executor","applifecycle."+"c"*32,"succeeded")):
            plan = {"webspace_id":scope.webspace_id,"target_version":"0.1.0","action":"update"}
            operation = self.application_store.put_operation(ApplicationOperation(operation_id=operation_id,
                application_id=application,kind="update",status=status,actor_ref=scope.actor_ref,
                subnet_ref=scope.subnet_ref,plan_digest=self.digest(plan),idempotency_key="cw:"+operation_id,
                expected_revision=1,revision=1,plan=plan))
            self.operations[widget_id]=operation
            owner_surface=next(row for row in publication["document"]["capability_surfaces"] if row["id"]==widget_id)
            target_ref="surface:"+widget_id
            profile["workspace_observation_bindings"].append({"surface_ref":target_ref,
                "expected_surface_digest":self.digest(owner_surface),"binding_contract":"adaos.ui.task_progress.v1",
                "application_id":application,"operation_id":operation_id,"webspace_id":scope.webspace_id,"node_id":scope.node_id})
            profile["implementation_mappings"].append({"logical_ref":target_ref,"implementation_ref":"application-operation:"+operation_id,"status":"mapped"})
        if preview_address:
            profile=add_preview_binding(publication,profile,preview_address,scope)
        binding_state=put_profile(normalize_binding_state({},project_ref=publication["seed"]["project_ref"]),profile)
        binding_state=select_profile(binding_state,profile["profile_id"],phase="prototype",confirmed=True)
        profile=selected_observation_profile({"data_binding":binding_state})
        bind_operation_activity(ctx.bus,ctx)
        source = scenario(ctx.paths.dev_scenarios_dir(), HOST, publication["compiled"]["webui"])
        retained_owner = self.receipt()
        workflow = SimpleNamespace(_committed_prototype_publication=lambda *_: publication)
        source_ref = capture_automation_sources(workflow=workflow, object_type="scenario", object_id=HOST,
            acceptance=acceptance, state_dir=state, artifacts=[("scenario",HOST,source)],attachments=[],
            created_at="2026-12-10T00:00:00Z",observation_profile=profile,observation_scope=scope)
        worker_space = base / "isolated-automation-worker"
        materialize_source_snapshot(state_dir=state,reference=source_ref,workspace=worker_space)
        worker=LocalSkillFactoryWorker(state_dir=state,repo_root=base,
            dev_skills_root=Path(ctx.paths.dev_skills_dir()),dev_scenarios_root=source.parent)
        worker._sync_artifacts({"target":{"type":"scenario","id":HOST},"forge":{"source_snapshot":source_ref}},worker_space)
        receipt=json.loads((source/"workspace.owner-bindings.json").read_text(encoding="utf-8"))
        webui=json.loads((source/"webui.json").read_text(encoding="utf-8"))
        assert prototype_webui_digest(webui) == receipt["after_webui_digest"]
        assert self.receipt()==retained_owner
        destination=Path(ctx.paths.scenarios_workspace_dir()) / HOST
        # Only this test-local host is adopted. The exact derived scenario is
        # rendered as an ordinary Desktop; this is not package delivery.
        shutil.copytree(source,destination)
        assert (destination/"webui.json").read_bytes() == (source/"webui.json").read_bytes()
        write_json(base/"decision-binding-receipt.json",{"schema":"adaos.e2e.bound_decision.v1",
            "scope":"isolated fixture acceptance, ordinary Automation Worker and exact live Desktop read; not production installation",
            "source_snapshot_digest":source_ref["digest"],"binding":receipt,"widget_id":surface["id"],
            "operations":{key:row.operation_id for key,row in self.operations.items()},
            "before_webui_digest":acceptance["webui_digest"],"after_webui_digest":prototype_webui_digest(webui)})

    async def responded(self,event):
        from adaos.services.builder.semantic_options import execute_response
        payload=event.payload or {}
        response=payload.get("response") or {}
        identity=str(response.get("interaction_id") or "")
        if identity not in self.ids.values() or not response.get("response_id"): return
        # Use the actual durable owner executor. It validates the consumed
        # command, assurance, current generation, option set and operation hash.
        result=await asyncio.to_thread(execute_response,self.admission,identity,response["response_id"])
        self.dispatches.append({"interaction_id":identity,"response_id":response["response_id"],"status":result["status"],
            "dispatch_id":result["dispatch_id"],"outcome":result.get("outcome")})
        write_json(base / "decision-receipt.json",self.receipt())

    def projection(self,kind):
        from adaos.services.pending_action_projection import project_pending_action_from_store
        return project_pending_action_from_store(self.ids[kind],principal=self.principal)

    def observation(self,kind):
        from adaos.services import conversation_store
        from adaos.services.pending_action_projection import task_review_reference
        # Stale control deliberately advertises the historical read address;
        # the Client must refresh canonical Pending Actions before opening it.
        if kind=="stale":
            interaction=conversation_store.get_interaction(self.ids[kind])
            generation,status,address=interaction["generation"],"input_required",self.addresses[kind]
        else:
            projection=self.projection(kind)
            generation,address=projection["interaction_ref"]["generation"],task_review_reference(projection)
            status="input_required" if address else ("completed" if projection["status"]=="succeeded" else "unknown")
        return {"task":{"id":"cw-option-"+kind,"revision":generation,"status":status,
            "label":"Outdated owner read" if kind=="stale" else "Review local presentation choices","can_cancel":False},
            "next_action":address}

    def receipt(self):
        from adaos.services import conversation_store
        after=json.loads((self.root / "semantic.webui.json").read_text(encoding="utf-8"))
        expected=copy.deepcopy(self.before)
        selected=next(row for row in after["capability_surfaces"] if row["id"]=="editions")["fixture"]["initial_selection_ref"]
        surface=next(row for row in expected["capability_surfaces"] if row["id"]=="editions")
        surface["fixture"]["initial_selection_ref"]=surface["proof"]["selected_ref"]=selected
        projections={}
        for kind,identity in self.ids.items():
            interaction=conversation_store.get_interaction(identity)
            # A cancelled decision without response has no valid current
            # presentation. Retain the old address and the authoritative
            # terminal interaction separately, not a synthetic live projection.
            projection=self.projection(kind) if kind!="stale" else {"status":interaction["status"],
                **self.addresses[kind]["address"]}
            response_id=(interaction.get("metadata") or {}).get("latest_response_id")
            response=conversation_store.get_interaction_response(response_id) if response_id else None
            dispatch=conversation_store.get_interaction_dispatch(response_id=response_id) if response_id else None
            projections[kind]={"status":projection["status"],"interaction_ref":projection["interaction_ref"],
                "subject_digest":projection["subject_digest"],"plan_digest":projection["plan_digest"],
                "response_id":response_id,"actor_id":(response or {}).get("actor_id"),"dispatch_status":(dispatch or {}).get("status"),
                "dispatch_id":(dispatch or {}).get("dispatch_id"),"attempt_count":(dispatch or {}).get("attempt_count")}
        return {"revision":self.workflow.current_prototype_revision("scenario",self.identity),"semantic_before":self.digest(self.before),
            "semantic_now":self.digest(after),"selection":selected,"only_local_selection_changed":after==expected,
            "projections":projections,"addresses":copy.deepcopy(self.addresses),"dispatches":copy.deepcopy(self.dispatches),
            "options":{key:[{"option_id":row["option_id"],"description":row["description"],"operation_digest":row["operation_digest"]}
                            for row in val["options"]] for key,val in self.options.items()}}


decision = None
router_service = None


class InstalledBuilder:
    """Real local Workspace activation/rollback of two exact package closures.

    Deliberately not a publication or a fabricated Application acceptance.
    Prepare and activate the actual required main-entrypoint skills through
    normal deployment hooks. Optional advanced entrypoints stay packaged but
    are not activated or invoked by this witness.
    """
    def __init__(self, package_root: Path):
        from adaos.services.artifact_pipeline.activation import WorkspaceActivationManager
        from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
        from adaos.services.artifact_pipeline.channels import ReleaseRepository
        package_root = package_root.resolve()
        qualified = json.loads((package_root / "receipt.json").read_text(encoding="utf-8"))
        if qualified.get("schema") != "adaos.e2e.builder_workbench_packages.v1":
            raise ValueError("Exact local package qualification required")
        source_store = ContentAddressedPackageStore(package_root / "packages")
        self.store = ContentAddressedPackageStore(Path(ctx.paths.state_dir()) / "artifact_pipeline/packages")
        repository = ReleaseRepository(package_root / "releases", source_branch="dev2027")
        self.plans = {key: repository.get_release("adaos_builder", qualified[key]["release_digest"])
                      for key in ("previous", "current")}
        print("Verifying exact Builder closures for isolated install", flush=True)
        for plan in self.plans.values():
            for package in plan.packages:
                archive, verified = source_store.read_verified(package.digest)
                if verified.ref != package: raise ValueError("Unverified fixture package closure")
                self.store.put(archive, expected_digest=package.digest)
        self.workspace = Path(ctx.paths.workspace_dir()).resolve()
        assert self.workspace.is_relative_to(base)
        self.manager = WorkspaceActivationManager(workspace_root=self.workspace, package_store=self.store,
            state_root=ctx.paths.state_dir(), delayed_verification_seconds=0)
        self.records = []
        self.reloads = []
        print("Exact closures are available in the isolated Core package store", flush=True)

    def check_files(self, lock):
        from adaos.services.artifact_pipeline.packages import _canonical_package_bytes
        for package in lock.components:
            archive, verified = self.store.read_verified(package.digest)
            root = self.workspace / package.materialization_path
            assert verified.ref == package
            with ZipFile(io.BytesIO(archive)) as bundle:
                for name in verified.file_names:
                    path = (root / name).resolve()
                    assert path.is_relative_to(root.resolve()) and path.is_file()
                    assert _canonical_package_bytes(path.read_bytes()) == bundle.read(name), (package.key, name)

    def check_skills(self, lock, *, activate=False):
        from adaos.services.project_deployment.default_runtime import AdaOSComponentLifecycleHooks
        from adaos.services.skill.runtime import SkillDirectoryNotFoundError
        hooks = AdaOSComponentLifecycleHooks(ctx)
        required = {"builder_skill", "builder_sdk_control_skill", "voice_chat_skill"}
        packages = [row for row in lock.components if row.kind == "skill" and row.artifact_id in required]
        assert {row.artifact_id for row in packages} == required
        result = []
        for package in packages:
            identity = {"kind":"skill","component_id":package.artifact_id,"version":package.version,
                        "package_digest":package.digest,"manifest_digest":package.manifest_digest}
            try:
                observed = hooks.health(**identity)
            except SkillDirectoryNotFoundError:
                if not activate: raise
                observed = {"ready":False,"reason":"not_activated"}
            activation = None
            if activate and observed.get("ready") is not True:
                print(f"Activating exact required Builder skill: {package.artifact_id}@{package.version}",flush=True)
                activation = hooks.activate(**identity)
                observed = hooks.health(**identity)
            if observed.get("ready") is not True: raise RuntimeError(f"Required Builder skill is not exact: {identity}")
            result.append({"identity":identity,"activation":activation,"health":dict(observed)})
        return result

    async def activate(self, name: str, *, fail_health=False):
        from adaos.services.artifact_pipeline.activation import ActivationError
        plan = self.plans[name]
        original = self.manager.load_lock()
        key = f"cw-builder-{name}-{'fail' if fail_health else 'activate'}"
        print(f"Starting isolated package activation: {key}",flush=True)
        loop = asyncio.get_running_loop()

        async def reload_host():
            observed = await webspace_runtime.reload_webspace_from_scenario("desktop", scenario_id=HOST)
            if not observed.get("ok") or not observed.get("accepted") or observed.get("scenario_id") != HOST or not observed.get("materialization",{}).get("ready"):
                raise RuntimeError("Actual installed Builder projection failed")
            await service.publish_projection("desktop")
            return observed

        def reload_runtime(lock):
            self.check_files(lock)
            skills = self.check_skills(lock, activate=True)
            projection = asyncio.run_coroutine_threadsafe(reload_host(), loop).result(timeout=120)
            self.reloads.append({"lock_digest":lock.to_dict()["lock_digest"],"slots":[row.to_dict() for row in lock.slots],
                                 "skills":skills,"projection":projection})
            return {"status":"completed","projection":projection["materialization_identity"]}

        def health_check(lock):
            self.check_files(lock)
            self.check_skills(lock)
            return not fail_health

        try:
            result = await asyncio.to_thread(self.manager.activate, plan, idempotency_key=key, slot_id="cw-builder",
                permission_decision={"approved":True,"actor":"user:cw-preview-owner","scope":"isolated synthetic owner only"},
                reload_runtime=reload_runtime, health_check=health_check)
        except ActivationError:
            if not fail_health or original is None: raise
            after = self.manager.load_lock()
            assert after == original, "Failed upgrade replaced the old Workspace authority"
            operation = json.loads(self.manager.operation_path(self.manager.operation_id(key)).read_text(encoding="utf-8"))
            if operation.get("runtime_rollback",{}).get("status") != "completed" or "health check" not in str(operation.get("error") or ""):
                raise RuntimeError("Upgrade failure did not prove actual health-triggered runtime rollback")
            self.check_files(after)
            self.check_skills(after)
        else:
            if fail_health: raise RuntimeError("The intended failed upgrade was accepted")
            after = result.workspace_lock
            assert any(slot.release_digest == plan.release.release_digest for slot in after.slots)
            operation = json.loads(self.manager.operation_path(result.operation_id).read_text(encoding="utf-8"))
        record = {"request":key,"target":plan.release.release_digest,"lock":after.to_dict(),"operation":operation,
                  "actual_reload":self.reloads[-1],"failed_health":fail_health}
        self.records.append(record)
        write_json(base / "builder-delivery-receipts.json",self.records)
        print(f"Settled isolated package activation: {key} ({operation.get('status')})",flush=True)
        return record


installed = InstalledBuilder(args.builder_packages_dir) if args.builder_packages_dir else None


async def materialize(revision: str, *, advertise: bool):
    if revision not in revision_sources:
        raise ValueError("Unknown fixture revision")
    target={"schema":"adaos.builder.preview_target.v1","object_type":"scenario","object_id":SCENARIO,
            "scenario_id":SCENARIO,"stage":"prototype","revision":revision,"follow_active":False}
    service.set_preview_target(source_webspace_id="desktop",target=target)
    operation,_=service.reconciler.request(source_webspace_id="desktop",preview_webspace_id=preview,
        project_kind="scenario",project_id=SCENARIO,desired_scenario=SCENARIO,target_stage="prototype",target_revision=revision)
    result=await webspace_runtime.apply_builder_revision_materialization(preview,scenario_id=SCENARIO,
        revision=revision,preview_stage="prototype",event_payload={"source_webspace_id":"desktop","operation_id":operation["operation_id"]})
    if not result.get("ok") or not result.get("accepted"):
        raise RuntimeError("Actual Preview materialization failed: " + str(result.get("error") or result.get("detail") or result))
    # Consume the actual owner event/committed receipt through its normal
    # reconciler, with no hand-written materialization identity or ready flag.
    for attempt in range(80):
        observed=service.preview_inspection("desktop",SCENARIO)
        if observed["status"]=="ready": break
        await asyncio.sleep(.1)
    else:
        raise RuntimeError("The real owner materialization was not reconciled to the exact Preview")
    assert observed["operation_id"]==operation["operation_id"] and observed["destination"]["expected_revision"]==revision
    if authority_projection:
        assert observed["destination"]["expected_ui_digest"] == authority_source_proof["materialized_ui_digest"]
    if advertise:
        advertised.clear();advertised.update(observed)
    receipt={"observed":copy.deepcopy(observed),"materializer":result["materialization_identity"],
             "rebuild":webspace_runtime.describe_webspace_rebuild_state(preview)["builder_preview_receipt"]}
    receipts.append(receipt)
    write_json(base / "preview-receipts.json",receipts)
    return observed


async def initialize():
    global decision, router_service
    await gateway.start_y_server()
    if args.bound_decision_witness:
        from adaos.services.router.service import RouterService
        router_service = RouterService(ctx.bus,base)
        await router_service.start()
    if args.decision_witness:
        decision=DecisionWitness()
        if args.bound_decision_witness:
            preview_address=await materialize("002",advertise=False) if args.bound_preview_witness else None
            decision.materialize_bound_host(preview_address)
            from adaos.services.eventbus import emit
            emit(ctx.bus,"sys.ready",{},"cw.bound-owner-witness")
    if installed:
        service.set_active_draft(source_webspace_id="desktop",active_draft_id=None,runtime_scenario_id=SCENARIO,persist_projection=False)
        service.set_selected_project(source_webspace_id="desktop",object_type="scenario",object_id=SCENARIO,
                                     title="Conference translation (isolated fixture)",persist_projection=False)
        await installed.activate("previous")
    else:
        host=await webspace_runtime.reload_webspace_from_scenario("desktop",scenario_id=HOST)
        if not host.get("ok") or not host.get("accepted") or host.get("scenario_id") != HOST:
            raise RuntimeError("Fixture host materialization failed: "+str(host))
        write_json(base / "host-reload-receipt.json",host)
    if not args.bound_decision_witness:
        await materialize("001" if args.native_case else "002",advertise=True)
    if installed:
        await service.publish_projection("desktop")
@asynccontextmanager
async def lifespan(app):
    try:
        await initialize()
    except Exception:
        import traceback
        traceback.print_exc()
        raise
    try:
        yield
    finally:
        if router_service is not None:
            await router_service.stop()


app=FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=[args.client_origin],allow_methods=["*"],allow_headers=["*"])
from adaos.services.runtime_identity import runtime_identity_snapshot
from adaos.services.realtime_ingress import build_local_realtime_ingress

@app.get('/api/node/status')
def status():
    runtime={**runtime_identity_snapshot(),"runtime_port":args.browser_runtime_port,"environment":{"local_auth_required":True}}
    return {'ok':True,'role':'hub','node_id':'cw-preview-node','subnet_id':SUBNET,
        'environment':{'local_auth_required':True},'runtime':runtime,'lifecycle':{'state':'ready','ready':True}}
@app.get('/api/node/summary')
def summary(): return status()
@app.get('/api/ping')
def ping(realtime_ingress:bool=False):
    payload=status()
    if realtime_ingress:
        payload["realtime_ingress"]=build_local_realtime_ingress(node_id=payload["node_id"],subnet_id=SUBNET,
            runtime=payload["runtime"],runtime_pid=os.getpid(),runtime_port=args.browser_runtime_port,record=None,enabled=False,
            expected_ports={},now=time.time())
    return payload
app.include_router(gateway.router)
app.include_router(node_api.router,prefix='/api/node')
app.include_router(personalization.router,prefix='/api')
app.include_router(builder.router,prefix='/api/builder')
if installed:
    from adaos.apps.api import tool_bridge
    app.include_router(tool_bridge.router,prefix='/api')

@app.get('/fixture/preview-observation', dependencies=[Depends(require_token)])
def observation(): return copy.deepcopy(advertised)

@app.get('/fixture/decision-observation/{kind}', dependencies=[Depends(require_token)])
def decision_observation(kind:str):
    if decision is None or kind not in decision.ids: raise HTTPException(404)
    return decision.observation(kind)

@app.get('/fixture/decision-receipt', dependencies=[Depends(require_token)])
def decision_receipt():
    if decision is None: raise HTTPException(404)
    return decision.receipt()

@app.get('/fixture/decision-binding-receipt', dependencies=[Depends(require_token)])
def decision_binding_receipt():
    if not args.bound_decision_witness: raise HTTPException(404)
    return json.loads((base/"decision-binding-receipt.json").read_text(encoding="utf-8"))


@app.post('/fixture/bound-operation/fail', dependencies=[Depends(require_token)])
def fail_bound_operation():
    from dataclasses import replace
    if not args.bound_decision_witness: raise HTTPException(404)
    operation=decision.application_store.get_operation(decision.operations["pm-operation"].operation_id)
    changed=decision.application_store.save_operation(replace(operation,revision=operation.revision+1,status="failed",
        result={"error":{"message":"Isolated verification failed"}}),expected_revision=operation.revision)
    return changed.to_dict()


@app.post('/fixture/revision/{revision}', dependencies=[Depends(require_token)])
async def revision(revision:str, advertise:bool=False):
    try: return await materialize(revision,advertise=advertise)
    except ValueError as error: raise HTTPException(400,detail=str(error)) from error

@app.post('/fixture/preview-revoke', dependencies=[Depends(require_token)])
def preview_revoke():
    if installed: raise HTTPException(404)
    # Owner selection changes independently, without replacing the actual
    # room bytes. The old receipt cannot authorize a visible child forever.
    target={"schema":"adaos.builder.preview_target.v1","object_type":"scenario","object_id":SCENARIO,
            "scenario_id":SCENARIO,"stage":"prototype","revision":"003","follow_active":False}
    service.set_preview_target(source_webspace_id="desktop",target=target)
    return {"selected":service.get_workspace_binding("desktop")["preview_target"],
            "materialized":receipts[-1]["observed"]["destination"]}

@app.get('/fixture/receipts', dependencies=[Depends(require_token)])
def receipt_read(): return {"receipts":copy.deepcopy(receipts),"source_home":index.get_workspace("desktop").home_scenario,
    "preview_target":service.get_workspace_binding("desktop").get("preview_target"),
    "current_rebuild_receipt":webspace_runtime.describe_webspace_rebuild_state(preview).get("builder_preview_receipt"),
    "authority_publication":copy.deepcopy(authority_source_proof)}

@app.post('/fixture/builder-delivery/{mode}', dependencies=[Depends(require_token)])
async def builder_delivery(mode:str):
    if not installed or mode not in {"failed-upgrade", "upgrade"}:
        raise HTTPException(404)
    return await installed.activate("current",fail_health=mode=="failed-upgrade")

@app.get('/fixture/builder-delivery', dependencies=[Depends(require_token)])
def builder_delivery_receipts():
    if not installed: raise HTTPException(404)
    return {"records":installed.records,"current_lock":installed.manager.load_lock().to_dict()}

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=args.port,log_level='warning')
