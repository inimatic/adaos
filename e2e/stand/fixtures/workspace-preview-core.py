"""Isolated live Core/Yjs witness for exact inline workspace Preview.

The parent is a small ordinary WebUI host, not the installed Builder product.
The target is the retained model-free compiled Builder reference. Actual
Preview source history, topology, owner materialization, rebuild receipt,
review endpoint and Yjs ingress are used. Only the host's read projection is
pinned by the fixture so an independent owner revision change is observable.
The optional installed authoring witness uses only the explicitly authorized
existing subscription adapter and a closed synthetic case. No production
state or public publication is accessed.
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
parser.add_argument("--native-option-review-case", type=Path,
                    help="Review the exact retained native PM follow-up through canonical human decisions")
parser.add_argument("--native-model-replay-proof", type=Path,
                    help="Independently witnessed native renderer digest for the exact retained PM result")
parser.add_argument("--installed-native-evolution", action="store_true",
                    help="Review an ordinary Builder chat edit of a retained native app without inference")
parser.add_argument("--installed-native-copy-suggestion", action="store_true",
                    help="Use the same ordinary chat witness with one closed synthetic model response for scoped copy")
parser.add_argument("--installed-native-activity-order", action="store_true",
                    help="Review one exact named panel permutation in the retained independent PM, without a model")
parser.add_argument("--installed-native-activity-order-suggestion", action="store_true",
                    help="Use one closed synthetic model response for the same exact same-role review")
parser.add_argument("--installed-native-activity-advice-suggestion", action="store_true",
                    help="Review, refine and approve one localized optional tip from a closed synthetic response")
parser.add_argument("--installed-native-model-review", type=Path,
                    help="Exercise installed Builder against the exact closed provider response and an independent Core replay receipt")
parser.add_argument("--bound-decision-witness", action="store_true",
                    help="Render the exact Automation-derived PM decision port through its production scoped read")
parser.add_argument("--bound-preview-witness", action="store_true",
                    help="Compose the exact materialized Preview with the PM operation and decision owner ports")
parser.add_argument("--pm-rehearsal", action="store_true",
                    help="Connect the bound PM workspace to its isolated, persistent brief dialogue")
parser.add_argument("--native-case-dir", type=Path,
                    help="Retained actual native primary and completed managed follow-up directory")
parser.add_argument("--native-activity-case-dir", type=Path,
                    help="Retained actual native activity primary; materialize it as an isolated inspection fixture")
parser.add_argument("--native-authority-case-dir", type=Path,
                    help="Retained actual native v1 Core-owned publication and source")
parser.add_argument("--native-case", choices=("builder", "pm", "museum", "workshop", "builder_content", "builder_fields", "loan_returns", "loan_returns_context", "independent_directories"))
parser.add_argument("--studio-witness", action="store_true",
                    help="Explore the native workbench's exact owner-held WebUI in ordinary UI Studio")
parser.add_argument("--activity-layout-experiment", action="store_true",
                    help="Admit preview-only proportion experiments through the exact native activity offer")
parser.add_argument("--activity-layout-installed", action="store_true",
                    help="Render the localized Pro comparison action of the installed Builder over an exact native activity")
parser.add_argument("--native-authoring-series", type=Path,
                    help="Optional managed series for actual installed SDK authoring")
parser.add_argument("--native-authoring-run-id")
parser.add_argument("--authorized-subscription", action="store_true")
parser.add_argument("--resume-native-authoring", action="store_true",
                    help="Resume the exact isolated installed runtime after a completed publication; never repeat a model turn")
parser.add_argument("--automation-retry-witness", action="store_true",
                    help="Use the real local worker with one deterministic authoring adapter and a timed-out packaged test")
parser.add_argument("--activity-adoption-witness", action="store_true",
                    help="Activate an exact isolated Builder activity candidate and a local recipe Preview")
parser.add_argument("--activity-content-witness", action="store_true",
                    help="Read real retained dialogue and exercise the synthetic owner journey's review states")
parser.add_argument("--geometry-ticket-witness", action="store_true",
                    help="Admit normal Dev Ticket ingress exclusively in the isolated installed Builder")
parser.add_argument("--cold-preview", action="store_true",
                    help="Let the installed Builder action select its first exact Preview, rather than preselecting one in the witness")
parser.add_argument("--advisory-reference",choices=("builder","pm","required_notice"),
                    help="Compile an independently reviewed synthetic semantic advice reference")
parser.add_argument("--untitled-structural-group", action="store_true",
                    help="Use explicit title:null for the independent PM result grid without changing its owners")
args = parser.parse_args()
if args.activity_content_witness and not args.activity_adoption_witness:
    parser.error("Activity content qualification is restricted to the isolated recipe Builder witness")
if args.geometry_ticket_witness and not args.activity_content_witness:
    parser.error("Geometry feedback requires the separate isolated installed Builder witness")
if args.cold_preview and (not args.activity_content_witness or args.geometry_ticket_witness):
    parser.error("Cold Preview is its own isolated installed Builder case")
if args.activity_adoption_witness and (not args.builder_packages_dir or args.native_authoring_series
        or args.native_case or args.decision_witness or args.automation_retry_witness):
    parser.error("Activity adoption requires its separate installed Builder conformance stand")
if args.advisory_reference and (args.builder_packages_dir or args.native_case or args.decision_witness
        or args.automation_retry_witness or args.studio_witness):
    parser.error("Advisory-copy review is a separate deterministic semantic reference")
if args.untitled_structural_group and args.advisory_reference != "pm":
    parser.error("The structural group proof is the separate PM advisory reference")
if args.automation_retry_witness and (not args.builder_packages_dir or args.native_authoring_series
        or args.native_case or args.decision_witness):
    parser.error("Automation retry requires its separate isolated installed Builder")
if args.pm_rehearsal:
    args.bound_preview_witness = True
if args.bound_preview_witness:
    args.bound_decision_witness = True
if args.bound_decision_witness:
    args.decision_witness = True
    if args.native_case:
        parser.error("Bound decision witness is a separate PM Desktop")
if args.port in (8777, 8778, 3030):
    parser.error("Do not listen on the developer runtime/Client ports")
pm_evolution = args.installed_native_activity_order or args.installed_native_activity_advice_suggestion
if args.installed_native_evolution and not (
        args.native_case == ("pm" if pm_evolution else "independent_directories") and args.native_authority_case_dir
        and args.builder_packages_dir and not args.decision_witness and not args.native_authoring_series
        and not args.activity_layout_experiment and not args.authorized_subscription and not args.automation_retry_witness):
    parser.error("Installed native evolution requires its exact retained application and isolated Builder, without inference")
if args.installed_native_copy_suggestion and (not args.installed_native_evolution or pm_evolution):
    parser.error("Closed copy suggestion needs the ordinary installed evolution witness")
if args.installed_native_activity_order and not args.installed_native_evolution:
    parser.error("Activity order requires the ordinary installed evolution witness and its separate PM application")
if args.installed_native_activity_order_suggestion and not args.installed_native_activity_order:
    parser.error("Closed order suggestion requires the separate PM activity order witness")
if args.installed_native_activity_advice_suggestion and (not args.installed_native_evolution or args.installed_native_activity_order):
    parser.error("Closed tip suggestion requires the separate model-free PM advice source")
if args.installed_native_model_review and not (args.native_case == "pm" and args.native_authority_case_dir
        and args.builder_packages_dir and not args.decision_witness and not args.native_authoring_series
        and not args.activity_layout_experiment and not args.authorized_subscription and not args.installed_native_evolution
        and not args.automation_retry_witness and not args.studio_witness and not args.resume_native_authoring):
    parser.error("Closed installed model review needs only the independent PM source, replay receipt and exact local Builder")
if (bool(args.native_case_dir or args.native_authority_case_dir or args.native_activity_case_dir) != bool(args.native_case)
        or sum(bool(value) for value in (args.native_case_dir, args.native_authority_case_dir, args.native_activity_case_dir)) > 1
        or (args.builder_packages_dir and (args.native_case or args.decision_witness)
            and not (args.activity_layout_installed or args.installed_native_evolution or args.installed_native_model_review))):
    parser.error("Native/decision witness options belong to the separate ordinary host")
if args.native_model_replay_proof and not (args.native_option_review_case and args.native_authority_case_dir
        and not args.native_authoring_series and not args.authorized_subscription and not args.builder_packages_dir):
    parser.error("Paired immutable review needs a staged review source and prior isolated replay proof, not inference")
if args.native_option_review_case and not (args.native_case == "pm"
        and (args.native_activity_case_dir or (args.native_authority_case_dir and args.native_model_replay_proof))
        and args.decision_witness and not args.bound_decision_witness and not args.studio_witness):
    parser.error("Native option review requires the ordinary PM source and canonical decision witness")
if args.native_activity_case_dir and (args.native_case not in {"builder", "pm", "workshop", "builder_content", "builder_fields"}
        or (args.decision_witness and not args.native_option_review_case) or args.studio_witness):
    parser.error("Native activity inspection requires its own ordinary Builder or PM fixture")
if args.native_case in {"workshop","builder_content"} and not args.native_activity_case_dir:
    parser.error("These cases require the raw-source activity inspection fixture")
if args.native_case == "builder_fields" and not (args.native_activity_case_dir or args.native_authority_case_dir):
    parser.error("Exact raw field-value activity source or committed owner publication is required")
if args.native_case in {"loan_returns", "loan_returns_context"} and (not args.native_authority_case_dir or args.decision_witness or args.studio_witness):
    parser.error("Local resource activity requires the exact committed native owner publication")
if args.native_case == "independent_directories" and (not args.native_authority_case_dir or args.decision_witness or args.studio_witness):
    parser.error("Independent directories require their exact ordinary committed native owner publication")
if args.studio_witness and (not args.native_authority_case_dir or args.native_case not in {"builder","pm"}):
    parser.error("UI Studio qualification needs a retained native workbench")
if args.activity_layout_experiment and (args.studio_witness or not args.native_authority_case_dir or args.native_case!="builder_fields"):
    parser.error("Activity proportions require the exact retained native Builder activity")
if args.activity_layout_installed and (not args.activity_layout_experiment or not args.builder_packages_dir
        or args.decision_witness or args.native_authoring_series or args.activity_adoption_witness
        or args.automation_retry_witness or args.advisory_reference):
    parser.error("Installed activity proportions require the exact local Builder closure and one native source")
if args.native_authoring_series and not (args.builder_packages_dir and args.native_authoring_run_id
        and args.authorized_subscription):
    parser.error("Installed native authoring requires exact packages and explicit subscription authorization")
base = args.runtime_dir.resolve()
if args.resume_native_authoring:
    if not (args.native_authoring_series and args.authorized_subscription
            and args.native_authoring_run_id and args.builder_packages_dir
            and base.is_dir() and base.is_relative_to(args.native_authoring_series.resolve().parent)
            and (".tmp" in base.parts or "tmp" in base.parts)):
        parser.error("Resume is restricted to an existing managed isolated authoring run")
    if not all(part.isalnum() for part in args.native_authoring_run_id.split("-")):
        parser.error("Use the exact bounded retained run identity")
    retained_run=args.native_authoring_series.resolve()/"runs"/args.native_authoring_run_id
    if not (retained_run/"receipt.json").is_file() or not (retained_run/"builder"/"authority-projection.json").is_file():
        parser.error("Resume requires a retained completed Builder publication")
    retained_receipt=json.loads((retained_run/"receipt.json").read_text("utf-8"))
    if retained_receipt.get("run_id")!=args.native_authoring_run_id or retained_receipt.get("production_effects") is not False:
        parser.error("Unexpected retained isolated run receipt")
elif base.exists() and any(base.iterdir()):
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
    for name in ("builder","context_control","resources"):
        source=authority_case_dir / "authority-state" / name
        if source.is_dir():
            shutil.copytree(source,base / "state" / name)
TOKEN = "fixture-workspace-preview"
SUBNET = "cw-preview-subnet"
SCENARIO = ("cw_retry_check" if args.automation_retry_witness else
            "cw_native_" + args.native_case if args.native_case else
            "cw_advice_" + args.advisory_reference if args.advisory_reference else "builder_reference")
HOST = "builder" if args.builder_packages_dir else "pm_reference" if args.bound_decision_witness else "cw_preview_host"
# The installed-source witness must not inherit a developer's model, proxy,
# Root or remote-registry credentials. No outbound service is necessary.
for key in ("ADAOS_ROOT_TOKEN", "ADAOS_ROOT_LLM_TOKEN", "ADAOS_LLM_ROOT_TOKEN", "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY", "ADAOS_AI_BRIDGE_URL", "ADAOS_AI_BRIDGE_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            "ADAOS_ARTIFACT_ATTESTATIONS_MODE","ADAOS_ARTIFACT_SIGNING_ISSUER","ADAOS_ARTIFACT_SIGNING_KEY_FILE"):
    os.environ.pop(key, None)
local_api = f"http://127.0.0.1:{args.port}"
os.environ.update(ADAOS_BASE_DIR=str(base), ADAOS_TOKEN=TOKEN, ADAOS_CREDENTIAL_VAULT_BACKEND="file",
                  ENV_TYPE="dev", ADAOS_ZONE_ID="lo", ADAOS_SUBNET_ID=SUBNET, ADAOS_TESTING="1",
                  ADAOS_RUNTIME_TRANSITION_ROLE="active", ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED="1",
                  # Explicit control override prevents the workstation's real
                  # supervisor discovery from superseding this isolated owner.
                  ADAOS_CONTROL_URL=local_api, ADAOS_CONTROL_BASE=local_api,
                  ADAOS_API_BASE=local_api, ADAOS_ROOT_LLM_BASE_URL=local_api, ADAOS_LLM_ROOT_BASE_URL=local_api,
                  PIP_NO_INDEX="1", UV_OFFLINE="1", NO_PROXY="127.0.0.1,localhost")
if args.automation_retry_witness or args.installed_native_evolution or args.native_model_replay_proof or args.installed_native_model_review:
    # A detached worker must fail closed rather than accidentally acquire a
    # real model if the deterministic adapter injection is lost.
    no_model=base/"qualification-model-execution-forbidden.exe"
    assert not no_model.exists()
    os.environ["ADAOS_CODEX_EXECUTABLE"]=str(no_model)
if (args.installed_native_model_review or args.installed_native_copy_suggestion or args.installed_native_activity_order_suggestion
        or args.installed_native_activity_advice_suggestion):
    for key in ("ADAOS_AI_BRIDGE_URL", "ADAOS_AI_BRIDGE_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"):
        os.environ.pop(key, None)
if args.native_authoring_series or args.installed_native_evolution or args.installed_native_model_review:
    # Ordinary isolated private Application creation requires publisher
    # identity. Never read or reuse the workstation's actual signing key.
    key=base/"state/private_recovery/cw-qualification-signing-key"
    key.parent.mkdir(parents=True,exist_ok=True)
    if args.resume_native_authoring:
        assert key.is_file() and key.resolve().is_relative_to(base) and key.stat().st_size==32
    else:
        with key.open("xb") as stream:
            key.chmod(0o600)
            stream.write(os.urandom(32))
    os.environ.update(ADAOS_ARTIFACT_ATTESTATIONS_MODE="publish",
        ADAOS_ARTIFACT_SIGNING_ISSUER="cw-qualification-only",ADAOS_ARTIFACT_SIGNING_KEY_FILE=str(key),
        GIT_ALLOW_PROTOCOL="file",GIT_TERMINAL_PROMPT="0")
def loopback(value):
    if value is None or value in {"localhost", "", b"localhost"}:
        return True
    try: return ipaddress.ip_address(value).is_loopback
    except ValueError: return False

from urllib.parse import urlparse
client_origin=urlparse(args.client_origin)
assert client_origin.scheme=="http" and loopback(client_origin.hostname) and client_origin.port
allowed_ports={args.port, client_origin.port}
assert not allowed_ports.intersection({8777,8778,3030}),"Use isolated stand endpoints only"
# On Windows asyncio creates its self-pipe using a private ephemeral
# socketpair. Allow only that standard-library operation in its own thread;
# ordinary HTTP clients still cannot connect to any other local service.
from threading import local as thread_local
pair_scope=thread_local()
_socketpair=socket.socketpair
def local_socketpair(*arguments,**keywords):
    previous=getattr(pair_scope,"active",False)
    pair_scope.active=True
    try: return _socketpair(*arguments,**keywords)
    finally: pair_scope.active=previous
socket.socketpair=local_socketpair
_connect, _connect_ex, _getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo
def allow_address(address):
    return not isinstance(address, tuple) or (loopback(address[0]) and
        (address[1] in allowed_ports or getattr(pair_scope,"active",False)))
def local_connect(sock, address):
    if not allow_address(address):
        raise OSError("isolated workspace stand denies nonfixture socket")
    return _connect(sock, address)
def local_connect_ex(sock, address):
    if not allow_address(address):
        raise OSError("isolated workspace stand denies nonfixture socket")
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
native_authoring = native_provider = native_run = None
if args.native_authoring_series:
    import importlib.util
    import hashlib
    from adaos.services.ai import service as ai_service
    from adaos.services.personalization_runtime import current_user_id
    series=args.native_authoring_series.resolve()
    assert ".tmp" in series.parts or "tmp" in series.parts
    run_id=args.native_authoring_run_id
    assert all(part.isalnum() for part in run_id.split("-"))
    native_run=series/"runs"/run_id
    if not args.resume_native_authoring:
        native_run.mkdir(parents=True,exist_ok=False)
    else:
        assert native_run.is_dir()
    module=importlib.util.spec_from_file_location("cw_native_installed_qualification",
        Path(__file__).resolve().parents[1]/"qualify-composable-workspaces-native.py")
    native_authoring=importlib.util.module_from_spec(module)
    module.loader.exec_module(native_authoring)
    native_provider=native_authoring.CodexSubscriptionProvider(series,run_id,"gpt-6.2-sol")
    owner="user:"+current_user_id(ctx)
    actor_state=Path(getattr(ctx,"authority_state_dir",None) or ctx.paths.state_dir()).resolve()
    assert actor_state.is_relative_to(base) and owner=="user:cw-preview-owner"
    ai_service._SERVICES[(str(actor_state),owner)]=ai_service.AIService(
        actor_state/"ai"/hashlib.sha256(owner.encode()).hexdigest(),owner,provider=native_provider)
    if not args.resume_native_authoring:
        native_authoring.write(native_run/"receipt.json",{"schema":"adaos.e2e.installed_native_authoring.v1",
            "run_id":run_id,"provider":"existing_subscription_qualification_only","model":"gpt-6.2-sol",
            "production_effects":False})
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from adaos.apps.api import node_api, personalization, builder
from adaos.apps.api.auth import require_token
from adaos.services.workspaces import index
from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW
from adaos.services.builder.workbench import (BuilderWorkbenchService, _on_builder_preview_webspace_reloaded,
    _on_builder_context_selected, _on_builder_source_webspace_reloaded)
from adaos.domain.project_events import BUILDER_CONTEXT_SELECTED
from adaos.services.scenario import webspace_runtime
from adaos.services.yjs import gateway_ws as gateway
from adaos.services.ui_capabilities import validate_webui_capabilities

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces"

def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def scenario(root, identity, webui, *, title=None):
    source = Path(root) / identity
    source.mkdir(parents=True, exist_ok=True)
    (source / "scenario.yaml").write_text(f"id: {identity}\nname: {identity}\ntitle: {json.dumps(title, ensure_ascii=False) if title else identity}\ntype: desktop\nversion: 0.1.0\nui:\n  manifest: webui.json\ndepends: []\n", encoding="utf-8")
    admission=validate_webui_capabilities(webui)
    if not admission["ok"]: raise ValueError(json.dumps(admission["findings"],ensure_ascii=False))
    write_json(source / "webui.json", webui)
    return source


def plain_page(identity, widgets):
    return {"schema":"adaos.webui.v1", "ui":{"application":{"desktop":{"pageSchema":{
        "id": identity, "title": identity,
        "layout":{"version":2,"pattern":"document","density":"comfortable","contentWidth":"fluid","scroll":"regions","regions":[{
            "id":"main","role":"main","priority":100,"scroll":"region","size":{"grow":1},"presentation":{"wide":"pane","compact":"stack"}}]},
        "widgets":widgets}}}}}


reference = json.loads((FIXTURES / "builder.compiled.webui.json").read_text(encoding="utf-8"))
if args.activity_adoption_witness:
    from adaos.e2e.activity_experience_conformance import recipe_preview_reference
    reference = recipe_preview_reference()
if args.automation_retry_witness:
    reference=plain_page(SCENARIO,[{"id":"cw-retry-result","type":"static.markdown","area":"main",
        "inputs":{"markdown":"Isolated readiness check. The exact accepted fixture remains unchanged."}}])
    # The witness is a pure exhausted-check case, not mixed source failure.
    # Use the same versioned raw ABI as the packaged Worker validation.
    from jsonschema import Draft202012Validator
    schema=json.loads((ROOT/"src/adaos/abi/webui.v1.schema.json").read_text("utf-8"))
    Draft202012Validator(schema).validate(reference)
native_primary = None
native_assets = None
native_activity_locales = None
native_activity_verdict = None
native_resource_binding = None
native_directory_bindings = None
advice_proof = None
authority_projection = None
authority_source_proofs = {}
studio_source_proofs = {}
studio = studio_experiment = None
if args.advisory_reference:
    from adaos.e2e.activity_experience_conformance import advisory_activity_reference, structural_advisory_reference
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
    from adaos.services.resources.prototype import prototype_webui_digest
    if args.advisory_reference == "required_notice":
        from adaos.e2e.activity_required_notice_conformance import required_notice_reference
        candidate, brief, proof = required_notice_reference("project:" + SCENARIO)
    else:
        candidate,brief,proof=(structural_advisory_reference(ROOT) if args.untitled_structural_group
                              else advisory_activity_reference(ROOT,args.advisory_reference))
    compiled=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref="project:"+SCENARIO)
    assert compiled["semantic_document"]["layout"]==brief["interface_context"]["layout"]
    assert not compiled["semantic_document"]["automation_requirements"]
    if args.advisory_reference == "required_notice":
        assert not compiled["semantic_document"]["views"] and not compiled["prototype_resources"]
        assert compiled["task_acceptance"]["static_status"] == "passed"
        assert compiled["task_acceptance"]["status"] == "runtime_acceptance_pending"
        source = proof["required_notice"]["source_to_moment"]["moment_ref"]
        assert any(proof["heading"] in path for path in compiled["source_map"][source])
    if args.untitled_structural_group:
        from adaos.services.ui_widget_inputs import flatten_widgets
        retained = proof["structural_group"]
        rows = flatten_widgets(compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"])
        group = next(row for row in rows if row["id"] == retained["widget_id"])
        assert group["type"] == "layout.group" and group["inputs"]["layout"] == "grid"
        assert "title" not in group and "title_i18n" not in group and "actions" not in group
        assert [row["id"] for row in group["children"]] == retained["member_ids"]
        assert compiled["source_map"][retained["semantic_ref"]]
    reference=compiled["webui"]
    native_activity_locales=compiled["locale_dictionaries"]
    advice_proof={**proof,"semantic_digest":compiled["semantic_digest"],"authored_ui_digest":prototype_webui_digest(reference),
                  "revision":"001","project_ref":"scenario:"+SCENARIO}
    write_json(base/"advisory-source-proof.json",advice_proof)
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
if args.native_activity_case_dir:
    from adaos.e2e.activity_experience_conformance import native_activity_oracle
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
    case_dir = args.native_activity_case_dir.resolve()
    prepared = json.loads((case_dir / "prepared.json").read_text(encoding="utf-8"))
    candidate = json.loads((case_dir / "actual-candidate.json").read_text(encoding="utf-8"))
    retained = json.loads((case_dir / "compiled.json").read_text(encoding="utf-8"))
    recompiled = compile_semantic_prototype_candidate(candidate, brief=prepared["prototype_brief"],
                                                     project_ref="project:" + SCENARIO)
    assert recompiled["semantic_document"] == retained["semantic_document"] and recompiled["webui"] == retained["webui"]
    if prepared["prototype_brief"]["interface_context"]["authority"] == "admitted_prototype_design":
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle
        verdict = proposed_activity_oracle(args.native_case, recompiled, prepared["prototype_brief"])
    else:
        verdict = native_activity_oracle(ROOT, args.native_case, recompiled, prepared["prototype_brief"])
    assert verdict == json.loads((case_dir / "primary-oracle.json").read_text(encoding="utf-8"))
    native_activity_verdict=verdict
    native_primary = reference = retained["webui"]
    native_activity_locales = retained["locale_dictionaries"]
    write_json(base / "native-activity-source-proof.json", {
        "scope": "retained actual native candidate; isolated source inspection only",
        "semantic_digest": retained["semantic_digest"], "oracle": verdict,
        "human_acceptance": False, "production_publication": False})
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
    projections=[authority_projection]
    predecessor_path=authority_case_dir / "prior-publication-after-successor.json"
    if predecessor_path.is_file():
        previous=json.loads(predecessor_path.read_text(encoding="utf-8"))
        historical=generation_publication_projection(authority_workflow,publication_ref=previous["publication_ref"])
        assert historical==previous and not historical["is_current"]
        revision_sources[historical["revision"]]=historical["webui"]
        projections.append(historical)
    # The immutable authored bytes and stage-enriched runtime WebUI have
    # intentionally distinct digests. Prove history resolution and derive the
    # expected presentation overlay independently; never equate the two hashes.
    from adaos.sdk.builder.prototype import read_revision
    from adaos.services.resources.prototype import prototype_webui_digest
    # Independently derive the existing typed runtime i18n display refs from
    # the same retained publication, never current mutable DEV dictionaries.
    def localize_display(row, dictionaries):
        if isinstance(row,list):
            for item in row: localize_display(item,dictionaries)
        elif isinstance(row,dict):
            for field,item in row.items():
                if field in {"dataSource","actions","initialState","params","dataParams","dictionary"}: continue
                if (field.endswith("_i18n") and isinstance(item,dict) and isinstance(item.get("key"),str)
                        and set(item)<={"key","fallback","params","dataParams","translations"}):
                    translations=dict(item.get("translations") or {})
                    for locale in ("en","ru"):
                        text=dictionaries.get(locale,{}).get(item["key"])
                        if isinstance(text,str) and text.strip(): translations.setdefault(locale,text)
                    if translations:item["translations"]=translations
                else:localize_display(item,dictionaries)
    def expected_presentation_digest(webui, locales, revision):
        enriched = copy.deepcopy(webui)
        localize_display(enriched,locales)
        application = enriched["ui"]["application"]
        page = application["desktop"]["pageSchema"]
        # Independently resolve the existing choice token + exact owner locale
        # key to display specs. Do not use the renderer's active dictionary or
        # call the product projection helper as its own oracle.
        from adaos.services.ui_widget_inputs import flatten_widgets
        choice_inputs={"ui.table":"columns","ui.list":"meta","item.details":"fields","collection.board":"cardFields"}
        pages=[page]+[modal.get("schema",modal) for modal in (application.get("modals") or {}).values()]
        for screen in pages:
            for widget in flatten_widgets(screen.get("widgets") or []):
                for action in widget.get("actions") or []:
                    confirmation=action.get("confirmation") or {}
                    for text_field in ("message_i18n","confirmLabel_i18n"):
                        item=confirmation.get(text_field)
                        if isinstance(item,dict) and isinstance(item.get("key"),str) and set(item)<={"key","fallback","params","dataParams","translations"}:
                            translations={locale:d[item["key"]] for locale,d in locales.items()
                                if locale in {"en","ru"} and isinstance(d.get(item["key"]),str) and d[item["key"]].strip()}
                            translations.update(item.get("translations") or {})
                            if translations:item["translations"]=translations
                field_name=choice_inputs.get(widget["type"])
                for field in (widget.get("inputs") or {}).get(field_name,[]) if field_name else []:
                    prefix=field.get("valueI18nPrefix")
                    labels=field.get("valueLabels")
                    if not prefix or not isinstance(labels,dict) or field.get("optionsDataSource") or len(labels)>128:continue
                    specs=copy.deepcopy(field.get("valueLabelI18n") or {})
                    if len(set(specs)|set(labels))>128:continue
                    for value,fallback in labels.items():
                        if value in {"__proto__","constructor","prototype"}:continue
                        explicit=specs.get(value,{})
                        key=explicit.get("key",prefix+value)
                        translated={locale:locale_dict[key] for locale,locale_dict in locales.items()
                            if locale in {"en","ru"} and isinstance(locale_dict.get(key),str) and locale_dict[key].strip()}
                        translated.update(explicit.get("translations") or {})
                        if translated:specs[value]={"key":key,"fallback":fallback,**explicit,"translations":translated}
                    if specs:field["valueLabelI18n"]=specs
        experience = (page.get("meta") or {}).get("builder", {}).get("activity_experience")
        if isinstance(experience, dict) and experience.get("observation") in {"fixture","none"}:
            from adaos.services.ui_widget_inputs import flatten_widgets
            for widget in flatten_widgets(page["widgets"]):
                source=widget.get("dataSource")
                if isinstance(source,dict) and source.get("kind")=="static" and source.get("literal") is True:
                    localize_display(source,locales)
        assert page["widgets"], "Qualification needs an actual nonempty authored composition"
        page["title"] = f"proto:{revision} " + str(page.get("title") or SCENARIO).strip()
        markers = {"releaseStage":"ALPHA","releaseStageSource":"builder_materialization",
                   "materialization":{"stage":"prototype","revision":revision,"sourceSpace":"dev"}}
        page["_adaos"] = {**(page.get("_adaos") or {}), **markers}
        for modal in (application.get("modals") or {}).values():
            owner = (modal.get("_adaos") or {}).get("component")
            if not owner or owner == {"type":"scenario","id":SCENARIO}:
                modal["_adaos"] = {**(modal.get("_adaos") or {}), **markers}
        return prototype_webui_digest(enriched)
    for projection in projections:
        revision = projection["revision"]
        retained_revision = read_revision("scenario", SCENARIO, revision)
        assert retained_revision["publication_ref"] == projection["publication_ref"]
        assert retained_revision["after_webui"] == projection["webui"]
        assert prototype_webui_digest(projection["webui"]) == projection["webui_digest"]
        proof = {key:projection[key] for key in
            ("publication_ref","project_ref","revision","is_current","semantic_digest","webui_digest")}
        proof["materialized_ui_digest"] = expected_presentation_digest(projection["webui"],projection["locale_dictionaries"],revision)
        authority_source_proofs[revision]=proof
    write_json(base / "authority-source-proof.json", authority_source_proofs[authority_projection["revision"]])
    if len(authority_source_proofs)>1:
        write_json(base / "authority-lineage-proof.json",authority_source_proofs)
    if args.native_model_replay_proof or args.installed_native_model_review:
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle, retained_compiler_payload
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate

        staged=json.loads((authority_case_dir / "receipt.json").read_text("utf-8"))
        assert staged["schema"]=="adaos.e2e.native_semantic_review_source.v1" and not staged["semantic_effect_applied"]
        assert staged["native_base_ref"]==authority_projection["publication_ref"]
        prepared=json.loads((authority_case_dir / "prepared.json").read_text("utf-8"))
        candidate=json.loads((authority_case_dir / "actual-candidate.json").read_text("utf-8"))
        authored=compile_semantic_prototype_candidate(candidate,brief=prepared["prototype_brief"],project_ref="project:"+SCENARIO)
        retained_compiler_payload(json.loads((authority_case_dir / "compiled.json").read_text("utf-8")),authored)
        assert authority_projection["semantic_document"]==authored["semantic_document"]
        native_activity_verdict=proposed_activity_oracle("pm",authored,prepared["prototype_brief"])
        assert native_activity_verdict==json.loads((authority_case_dir / "primary-oracle.json").read_text("utf-8"))
    if args.native_case in {"builder_fields", "loan_returns", "loan_returns_context", "independent_directories"}:
        # Unlike a fixture-authored inspection revision, this witness starts
        # with the retained Core-owned generation publication, including the
        # real local resource bundles. Independently readmit the exact raw
        # result, then prove the already committed source matches it.
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle, retained_compiler_payload
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
        from adaos.services.builder.prototype_publications import PrototypePublications
        prepared = json.loads((authority_case_dir / "prepared.json").read_text(encoding="utf-8"))
        candidate = json.loads((authority_case_dir / "actual-candidate.json").read_text(encoding="utf-8"))
        independently_compiled = compile_semantic_prototype_candidate(candidate,
            brief=prepared["prototype_brief"],project_ref="project:" + SCENARIO)
        retained_compiled = json.loads((authority_case_dir / "compiled.json").read_text(encoding="utf-8"))
        retained_compiler_payload(retained_compiled,independently_compiled)
        assert authority_projection["semantic_document"] == retained_compiled["semantic_document"]
        assert authority_projection["prototype_brief"] == prepared["prototype_brief"]
        verdict = proposed_activity_oracle(args.native_case, independently_compiled, prepared["prototype_brief"])
        assert verdict == json.loads((authority_case_dir / "primary-oracle.json").read_text(encoding="utf-8"))
        native_activity_verdict = {**verdict,"authority_publication":authority_source_proofs[authority_projection["revision"]]}
        materialized = PrototypePublications(authority_workflow.state_dir).ready(authority_projection["publication_ref"])["preparation"]
        assert materialized["compiled"]["webui"] == reference
        if args.native_case in {"loan_returns", "loan_returns_context"}:
            from adaos.services.resources.prototype import PrototypeResourceService
            [resource] = materialized["compiled"]["prototype_resources"]
            assert resource["resource_ref"] == verdict["resource_ref"]
            resource_type = resource["resource_type"]
            snapshot = PrototypeResourceService(state_dir=authority_workflow.state_dir).snapshot(resource_type)
            # Ordinary materialization adds its independent record revision
            # envelope. The seed values and associations must otherwise match.
            assert snapshot and snapshot["generation"] == 0
            assert snapshot["records"] == [{**row,"revision":1} for row in resource["records"]]
            status_field = next(row for row in authority_projection["semantic_document"]["resources"][0]["fields"]
                                if row["id"] == verdict["fields"]["status"])
            status_labels = {value:{locale:value for locale in ("en","ru")} for value in ("out","returned")}
            for option in status_field.get("options", []):
                if option["value"] in status_labels:
                    status_labels[option["value"]] = {locale:option["label"][locale] for locale in ("en","ru")}
            native_resource_binding = {"resource_type":resource_type,"bundle_digest":snapshot["bundle_digest"],
                "publication_ref":authority_projection["publication_ref"],"revision":authority_projection["revision"],
                "status_labels":status_labels}
            native_activity_verdict["runtime_resource"] = native_resource_binding
        elif args.native_case == "independent_directories":
            from adaos.services.resources.prototype import PrototypeResourceService
            service=PrototypeResourceService(state_dir=authority_workflow.state_dir)
            native_directory_bindings={}
            resources=materialized["compiled"]["prototype_resources"]
            assert {row["resource_ref"] for row in resources}==set(verdict["collections"])
            for resource in resources:
                identity=resource["resource_ref"];resource_type=resource["resource_type"]
                snapshot=service.snapshot(resource_type)
                assert snapshot and snapshot["generation"]==0
                assert snapshot["records"]==[{**row,"revision":1} for row in resource["records"]]
                assert sorted(row["id"] for row in snapshot["records"])==verdict["collections"][identity]["records"]
                fields=next(row["fields"] for row in authority_projection["semantic_document"]["resources"] if row["id"]==identity)
                captions={field["id"]:{option["value"]:{locale:option["label"][locale] for locale in ("en","ru")}
                            for option in field["options"]} for field in fields if field.get("options")}
                native_directory_bindings[identity]={"resource_type":resource_type,"bundle_digest":snapshot["bundle_digest"],
                    "choice_captions":captions}
            native_activity_verdict["runtime_directories"]=native_directory_bindings
        write_json(base / "native-activity-owner-source-proof.json",native_activity_verdict)
    if args.studio_witness or args.activity_layout_experiment:
        from adaos.services.builder.ui_studio import BuilderUIStudioService
        studio=BuilderUIStudioService.from_context()
        owner_before_studio=authority_workflow.describe("scenario",SCENARIO)
    if args.studio_witness:
        widgets=authority_projection["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
        primary=next(row["id"] for row in widgets if row["area"]=="result")
        dialogue=next(row["id"] for row in widgets if row["type"]=="ui.chat")
        intent={"schema":"adaos.builder.ui_studio_intent.v1","intent_id":"ui-intent:cw-conversation-workbench",
            "project_ref":"scenario:"+SCENARIO,"profile_ref":"conversation_workbench.v1",
            "base_revision":authority_projection["revision"],"goal":{"kind":"operate",
                "statement":"Explore result and dialogue proportions without changing the composed workspace.",
                "primary_ref":"view:"+primary},
            "views":[{"ref":"view:"+primary,"widget_id":primary,"role":"primary","priority":100},
                {"ref":"view:"+dialogue,"widget_id":dialogue,"role":"support","priority":80}],
            "relations":[{"id":"co-visible","kind":"co_visible","source_refs":["view:"+primary],
                "target_refs":["view:"+dialogue],"strength":"hard"}],
            "constraints":[{"id":"contracts","rule":"preserve_data_contracts","strength":"hard","weight":10,"refs":[]}],
            "responsive":{"wide_min_px":1180,"compact_strategy":"progressive_disclosure"},
            "provenance":{"kind":"benchmark","source":"cw-native-workbench"}}
        studio_experiment=studio.create_experiment(intent)
        assert studio_experiment["base_revision"]==authority_projection["revision"]
        assert all(row["evaluation"]["passed"] for row in studio_experiment["options"])
        write_json(base / "studio-experiment.json",studio_experiment)
elif args.resume_native_authoring:
    target_source=Path(ctx.paths.dev_scenarios_dir())/SCENARIO
    assert target_source.is_dir()
    revision_sources={}
else:
    target_source = scenario(ctx.paths.dev_scenarios_dir(), SCENARIO, reference,
                             title="Рецепты и покупки" if args.activity_adoption_witness else None)
    if native_assets:
        for locale in ("en", "ru"):
            write_json(target_source / f"assets/i18n/{locale}.json", json.loads((native_assets / f"{locale}.json").read_text(encoding="utf-8")))
    if native_activity_locales:
        for locale, dictionary in native_activity_locales.items():
            write_json(target_source / f"assets/i18n/{locale}.json", dictionary)
    changed = plain_page(SCENARIO,[{"id":"different-revision-only","type":"static.markdown","area":"main","inputs":{"markdown":"This is the independently selected newer revision."}}])
    revision_sources = {"002":reference, "003":changed}
    if native_primary is not None: revision_sources["001"] = native_primary
    if native_activity_locales: revision_sources = {"001": reference}
    for revision, webui in revision_sources.items():
        revision_value = {"schema":"adaos.builder.ui_revision.v1",
            "scenario_id":SCENARIO,"revision":revision,"after_webui":webui}
        if native_activity_locales:
            revision_value["locale_dictionaries"] = native_activity_locales
        write_json(target_source / "ui_revisions" / (revision + ".json"), revision_value)
    (target_source / "ui_revisions/current.txt").write_text("001\n" if native_activity_locales else "002\n", encoding="utf-8")
if args.automation_retry_witness:
    # A typed synthetic source project, not an installed or published business.
    import yaml
    project_root=Path(ctx.paths.dev_projects_dir())/SCENARIO
    project_root.mkdir(parents=True,exist_ok=False)
    project={"schema":"adaos.project.v1","kind":"project","id":SCENARIO,"version":"0.1.0","profiles":[],
        "components":{"owned":[{"ref":"scenario:"+SCENARIO,"role":"primary","exposure":"application",
            "lifecycle":"bound","relations":["presents"]}],"dependencies":[]},
        "entrypoints":[{"id":"main","presentation":"scenario:"+SCENARIO,"default":True,"bindings":{}}],
        "catalog":{"title":"Isolated readiness check","description":"Synthetic test-only owner", "categories":[],"tags":[]},
        "permission_profile":{"schema":"adaos.application.permission_profile.v1","required":[],"optional":[],"data_practices":{}},
        "lifecycle":{"uninstall":{"components":"remove_if_unreferenced","runtime_data":"retain","source_artifacts":"retain"}}}
    (project_root/"project.yaml").write_text(yaml.safe_dump(project,sort_keys=False),"utf-8")
host_webui = plain_page(HOST,[{"id":"host-title","type":"static.markdown","area":"main","inputs":{"markdown":"# Isolated exact Preview witness"}},
    {"id":"host-preview","type":"visual.workspacePreview","area":"main","inputs":{"minHeight":640},
     "dataSource":{"kind":"api","url":"/fixture/preview-observation","method":"GET","cacheTtlMs":0}}])
if (native_activity_verdict and native_activity_verdict.get("authoring_profile")) or advice_proof:
    # Independent ordinary host geometry over the exact native child. The
    # child's authored Pro Preview remains explicitly unbound; this is the
    # existing host's ready observation, not a new destination in the model.
    host_webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"][1]["inputs"]={
        "viewportSize":{"minPx":280,"preferredPx":640,"maxPx":960,"remember":True,"preferenceMode":"scoped"}}
if args.decision_witness:
    for kind in (("stale", "refine", "current") if args.native_option_review_case else ("stale", "current")):
        host_webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"].append({
            "id":"host-decision-"+kind, "type":"feedback.taskProgress","area":"main",
            "title": {"stale":"Retained outdated decision", "refine":"First proposal for review", "current":"Exact current owner decision"}[kind],
            "inputs":{"taskKey":"task"}, "dataSource":{"kind":"api","url":"/fixture/decision-observation/"+kind,
                "method":"GET","cacheTtlMs":0}})
if not args.builder_packages_dir and not args.bound_decision_witness:
    scenario(ctx.paths.scenarios_workspace_dir(), HOST, host_webui)
service = BuilderWorkbenchService.from_context()
if args.resume_native_authoring:
    preview=service.lookup_preview_webspace_id("desktop")
    assert preview and index.get_workspace("desktop").home_scenario==HOST
    assert service.relationships.require_preview_target(preview).source_webspace_id=="desktop"
    assert index.get_workspace(preview)
else:
    index.ensure_workspace("desktop")
    index.set_workspace_manifest("desktop",home_scenario=HOST)
    relation, _ = service.relationships.ensure("desktop",purpose=BUILDER_PROJECT_PREVIEW,scenario_id=SCENARIO)
    preview = relation.target_webspace_id
    index.ensure_workspace(preview)
    index.set_workspace_manifest(preview,kind="dev",source_mode="dev",home_scenario=SCENARIO)
# The full runtime registers decorated subscribers at startup; this bounded
# stand explicitly installs the production owner projection handlers it uses.
ctx.bus.subscribe("builder.preview.materialized", _on_builder_preview_webspace_reloaded)
ctx.bus.subscribe(BUILDER_CONTEXT_SELECTED, _on_builder_context_selected)
ctx.bus.subscribe("desktop.webspace.reloaded", _on_builder_source_webspace_reloaded)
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
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype
        from adaos.services.builder.workflow import BuilderWorkflowService
        from adaos.services.builder.semantic_graph import SemanticGraphService, INSPECTION_PROPERTY, INSPECTION_SELECTION
        from adaos.services.builder.semantic_admission import SemanticAdmissionService, PROPOSAL_SCHEMA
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
        proposals = [{"schema":PROPOSAL_SCHEMA,"status":"proposed","message":label,
            "ops":[{"kind":INSPECTION_SELECTION,"ref":self.ref,"value":value}]}
            for label,value in (("Inspect prior exact edition initially","artifact-old-r1"),("Start with no inspection",None))]
        self._presentation(proposals, instruction="Choose between inspecting the retained old edition and starting without selection; keep current edition and owner facts unchanged.",
            write_refs=[self.ref], write_properties={self.ref:[INSPECTION_PROPERTY]}, operation_kinds=[INSPECTION_SELECTION])

    def _presentation(self, proposals, *, instruction, write_refs, write_properties, operation_kinds,
                      kinds=("stale", "current"), max_ops=1, locale="en"):
        from adaos.services import conversation_interactions as interactions, conversation_store
        from adaos.services.builder.semantic_options import present_options
        from adaos.services.pending_action_projection import project_pending_action_from_store, task_review_reference
        from adaos.services.builder_context import digest
        self.principal = {"kind":"user","id":"cw-preview-owner","actor_id":self.actor}
        self.digest = digest
        self.ids, self.addresses, self.options, self.dispatches = {}, {}, {}, []
        profile = interactions.standard_capability_profile("web")
        for kind in kinds:
            packet = self.admission.begin(project_ref=self.project_ref, instruction=instruction,
                source_message_id="cw-options-"+kind, write_refs=write_refs,write_properties=write_properties,
                operation_kinds=operation_kinds,max_ops=max_ops)
            bound = present_options(self.admission,project_ref=self.project_ref,admission_id=packet["admission_id"],
                proposals=proposals,conversation_id="cw-semantic-option-dialogue",principal_scope=[self.actor],
                webspace_id="desktop",locale=locale)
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
        assert self._semantic_source()==self.before
        ctx.bus.subscribe("conversation.interaction.responded",self.responded)
        write_json(base / "decision-initial.json",self.receipt())

    def _semantic_source(self):
        return json.loads((self.root / "semantic.webui.json").read_text(encoding="utf-8"))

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
            preview_fixture=preview_address is not None, nested_analytics=args.pm_rehearsal, result_review=args.pm_rehearsal)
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
                application_id=application,kind="update",status="unknown" if args.pm_rehearsal else status,actor_ref=scope.actor_ref,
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
        if args.pm_rehearsal:
            from pm_rehearsal_workbench import SKILL, connect_dialogue
            import yaml

            # The accepted source and observation receipt remain at the exact
            # Worker checkpoint. The isolated executable attaches its own tool.
            executable = connect_dialogue(webui)
            write_json(destination / "webui.json", executable)
            manifest_path = destination / "scenario.yaml"
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            manifest.update(title="Product Manager rehearsal", depends=[SKILL])
            manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
            ctx.bus.subscribe("pm_rehearsal.launch_requested", self.start_rehearsal_executors)
        write_json(base/"decision-binding-receipt.json",{"schema":"adaos.e2e.bound_decision.v1",
            "scope":"isolated fixture acceptance, ordinary Automation Worker and exact live Desktop read; not production installation",
            "source_snapshot_digest":source_ref["digest"],"binding":receipt,"widget_id":surface["id"],
            "operations":{key:row.operation_id for key,row in self.operations.items()},
            "before_webui_digest":acceptance["webui_digest"],"after_webui_digest":prototype_webui_digest(webui)})

    async def start_rehearsal_executors(self, event):
        from dataclasses import replace
        from adaos.domain.application import utc_now
        from pm_rehearsal_workbench import SKILL

        payload = event.payload or {}
        if (event.source != SKILL or payload.get("actor_ref") != self.actor
                or payload.get("webspace_id") != "desktop" or not payload.get("brief_ref")):
            return
        # These are isolated executor adapters. The PM skill only submits the
        # approved brief, and the adapters own their independent task journals.
        for widget, status in (("pm-operation", "applying"), ("pm-site-operation", "succeeded")):
            reserved = self.operations[widget]
            current = self.application_store.get_operation(reserved.operation_id)
            if current.revision == reserved.revision and current.status == "unknown":
                self.application_store.save_operation(replace(
                    current, revision=current.revision + 1, status=status, updated_at=utc_now(),
                    result={"rehearsal_brief_ref": payload["brief_ref"]}), expected_revision=current.revision)

    async def responded(self,event):
        from adaos.services.builder.semantic_options import execute_response
        payload=event.payload or {}
        response=payload.get("response") or {}
        identity=str(response.get("interaction_id") or "")
        if identity not in self.ids.values() or not response.get("response_id"): return
        # Use the actual durable owner executor. It validates the consumed
        # command, assurance, current generation, option set and operation hash.
        result=await asyncio.to_thread(execute_response,self.admission,identity,response["response_id"])
        self._after_response(result)
        self.dispatches.append({"interaction_id":identity,"response_id":response["response_id"],"status":result["status"],
            "dispatch_id":result["dispatch_id"],"outcome":result.get("outcome")})
        write_json(base / "decision-receipt.json",self.receipt())

    def _after_response(self, result):
        pass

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
        decisions = self._decisions()
        after=json.loads((self.root / "semantic.webui.json").read_text(encoding="utf-8"))
        expected=copy.deepcopy(self.before)
        selected=next(row for row in after["capability_surfaces"] if row["id"]=="editions")["fixture"]["initial_selection_ref"]
        surface=next(row for row in expected["capability_surfaces"] if row["id"]=="editions")
        surface["fixture"]["initial_selection_ref"]=surface["proof"]["selected_ref"]=selected
        return {"revision":self.workflow.current_prototype_revision("scenario",self.identity),"semantic_before":self.digest(self.before),
            "semantic_now":self.digest(after),"selection":selected,"only_local_selection_changed":after==expected,
            **decisions}

    def _decisions(self):
        from adaos.services import conversation_store
        projections={}
        dispatches = []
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
            if args.pm_rehearsal and dispatch is not None:
                # The durable executor can finish before the rehearsal event callback runs.
                dispatches.append({"interaction_id": identity, "response_id": response_id, "status": dispatch["status"],
                                   "dispatch_id": dispatch["dispatch_id"], "outcome": dispatch.get("outcome")})
            projections[kind]={"status":projection["status"],"interaction_status":interaction["status"],
                "interaction_ref":projection["interaction_ref"],
                "subject_digest":projection["subject_digest"],"plan_digest":projection["plan_digest"],
                "response_id":response_id,"actor_id":(response or {}).get("actor_id"),"dispatch_status":(dispatch or {}).get("status"),
                "dispatch_id":(dispatch or {}).get("dispatch_id"),"attempt_count":(dispatch or {}).get("attempt_count")}
        return {"projections":projections,"addresses":copy.deepcopy(self.addresses),
            "dispatches": dispatches if args.pm_rehearsal else copy.deepcopy(self.dispatches),
            "options":{key:[{"option_id":row["option_id"],"description":row["description"],"operation_digest":row["operation_digest"]}
                            for row in val["options"]] for key,val in self.options.items()}}


class NativeOptionReviewWitness(DecisionWitness):
    """Replay the original Builder model output; only the real browser can adopt it."""

    def __init__(self):
        from adaos.services.builder.semantic_admission import SemanticAdmissionService
        from adaos.services.builder.semantic_graph import SemanticGraphService
        from adaos.services.builder.workflow import BuilderWorkflowService
        from adaos.services.builder_context import digest

        path = args.native_option_review_case.resolve()
        assert ".tmp" in path.parts or "tmp" in path.parts
        read = lambda name: json.loads((path / name).read_text("utf-8"))
        baseline, expected = read("compiled.json"), read("followup-compiled.json")
        actual = read("followup-proposal.json")
        retained = read("followup-admission.json")
        replay = read("followup-local-recheck.json")
        self.identity = SCENARIO
        self.project_ref = "scenario:" + self.identity
        self.root = target_source
        self.before = baseline["semantic_document"]
        self.expected = expected["semantic_document"]
        self.proposal = actual["proposal"]
        self.instruction = actual["request"]["source_request"]["instruction"]
        self.original_job = actual["root_job_id"]
        self.before_digest = digest(self.before)
        self.expected_artifact = read("followup-transaction.json")["artifact_digest"]
        self.native = bool(args.native_model_replay_proof)
        assert actual["model_calls"] == 1 and replay["retained_actual_proposal"] and replay["job_id"] == self.original_job
        assert actual["request"]["project_ref"] == self.project_ref and actual["request"]["source_revision"] == "001"
        assert retained["base_hash"] == self.before_digest == actual["request"]["base_hash"] == baseline["semantic_digest"]
        assert replay["verdict"]["semantic_digest"] == digest(self.expected)
        assert read("followup-transaction.json")["semantic_digest"] == digest(self.expected)
        if self.native:
            proof_path=args.native_model_replay_proof.resolve()
            assert ".tmp" in proof_path.parts or "tmp" in proof_path.parts
            independent=json.loads(proof_path.read_text("utf-8"))
            assert independent["schema"]=="adaos.e2e.native_semantic_evolution_replay.v1" and independent["new_inference_calls"]==0
            assert independent["provenance"]["followup_job"]==self.original_job and independent["provenance"]["proposal_digest"]==digest(self.proposal)
            assert independent["before"]["publication_ref"]==authority_projection["publication_ref"]
            assert independent["before"]["semantic_digest"]==self.before_digest and independent["after"]["semantic_digest"]==digest(self.expected)
            assert authority_projection["semantic_document"]==self.before and not (self.root/"semantic.webui.json").exists()
            self.expected_artifact=independent["after"]["renderer_digest"]
            self.expected_publication=independent["after"]["publication_ref"]
            self.initial_publication=authority_projection["publication_ref"]
            self.workflow=authority_workflow
            planned=self.workflow.lifecycle_state("scenario",self.identity)
            self.before_delivery=planned["delivery"]
            self.before_files=self._files()
            self.before_records=self._records(self.initial_publication)
        else:
            assert reference == baseline["webui"]
            self.workflow = BuilderWorkflowService(Path(ctx.paths.dev_skills_dir()), Path(ctx.paths.dev_scenarios_dir()),
                state_dir=Path(ctx.paths.state_dir()))
            write_json(self.root / "semantic.webui.json", self.before)
            write_json(self.root / "scenario.json", {"id":self.identity,"version":"0.1.0","ui":{"manifest":"webui.json"}})
            planned = self.workflow.transition("scenario", self.identity, "plan_change_set", metadata={
                "change_set_id":"cw-native-proposal-review", "request":self.instruction,
                "issues":[{"issue_id":"presentation","title":"Local inspection and translated context", "lane":"prototype",
                    "acceptance_criteria":["Keep parallel operations, records, accepted meaning, and the message template unchanged."]}],
                "prototype_acceptance_required": True})["workflow"]
        self.before_generation = planned["generation"]
        self.admission = SemanticAdmissionService(SemanticGraphService(self.workflow))
        # The compared alternative is only a smaller projection of the retained
        # Builder suggestion. Never hand-author a new app, operation or value.
        labels_only = {**self.proposal, "message":"Update only the translated context; keep the starting selection",
            "ops":[op for op in self.proposal["ops"] if op["kind"] == "label.set"]}
        assert 0 < len(labels_only["ops"]) < len(self.proposal["ops"])
        self._presentation([self.proposal, labels_only], instruction=self.instruction,
            write_refs=[row["ref"] for row in retained["write_masks"]],
            write_properties={row["ref"]:row["properties"] for row in retained["write_masks"]},
            operation_kinds=retained["operation_kinds"], max_ops=retained["max_ops"],
            kinds=("stale", "refine", "current"))
        assert next(row for row in self.options["current"]["options"] if row["ordinal"]==1)["semantic_digest"] == digest(self.expected)

    def _files(self):
        return {file.relative_to(self.root).as_posix():file.read_bytes() for file in self.root.rglob("*") if file.is_file()}

    def _semantic_source(self):
        if not self.native:
            return super()._semantic_source()
        head=self.workflow._committed_prototype_publication("scenario",self.identity)
        return head["compiled"]["semantic_document"]

    def _records(self, publication_ref):
        from adaos.services.builder.prototype_publications import PrototypePublications
        from adaos.services.resources.prototype import PrototypeResourceService

        publication=PrototypePublications(self.workflow.state_dir).load(publication_ref)
        resource=PrototypeResourceService(state_dir=self.workflow.state_dir)
        return {row["resource_ref"]:resource.snapshot(row["resource_type"])["records"]
                for row in publication["compiled"]["prototype_resources"]}

    def _after_response(self, result):
        if result["status"] == "succeeded":
            outcome = result["outcome"]
            assert outcome["revision"] == "002" and outcome["semantic_digest"] == self.digest(self.expected)
            assert outcome["artifact_digest"] == self.expected_artifact
            if self.native:
                projection = generation_publication_projection(self.workflow,publication_ref=outcome["publication_ref"])
                assert projection["is_current"] and projection["publication_ref"]==self.expected_publication
                assert projection["source_scope"]==authority_projection["source_scope"]
                assert projection["prototype_brief"]==authority_projection["prototype_brief"]
                revision_sources["002"]=projection["webui"]
                proof = {key:projection[key] for key in ("publication_ref","project_ref","revision","is_current","semantic_digest","webui_digest")}
                proof["materialized_ui_digest"]=expected_presentation_digest(projection["webui"],projection["locale_dictionaries"],"002")
                authority_source_proofs["002"]=proof
            else:
                revision_sources["002"] = json.loads((self.root / "ui_revisions/002.json").read_text("utf-8"))["after_webui"]

    def receipt(self):
        # Observe the completed owner dispatch first. Sampling mutable source
        # first could combine the predecessor document and a later terminal
        # dispatch in one fixture polling response.
        decisions = self._decisions()
        state = self.workflow.describe("scenario", self.identity)
        revision = self.workflow.current_prototype_revision("scenario", self.identity)
        native = None
        if self.native:
            native = self.workflow._committed_prototype_publication("scenario", self.identity)
            document=native["compiled"]["semantic_document"]
        else:
            document = json.loads((self.root / "semantic.webui.json").read_text("utf-8"))
        context = lambda source: next(surface for surface in source["capability_surfaces"] if surface["id"]=="project_context")["title"]
        result = {"scenario":self.identity, "revision":revision, "generation":state["generation"],
            "initial_generation":self.before_generation, "semantic_before":self.before_digest,
            "semantic_now":self.digest(document), "expected_successor":self.digest(self.expected),
            "proposal_digest":self.digest(self.proposal), "retained_model_job":self.original_job,
            "context_initial":context(self.before), "context_observed":context(document),
            "only_reviewed_changes":document == self.expected,
            "automation_started":bool((state.get("automation") or {}).get("head_task_id")),
            "prototype_accepted":bool(state["prototype"].get("acceptance")),
            "release_changed":bool((state.get("publication") or {}).get("release_record")),
            "provider_calls":0, **decisions}
        if revision != "001":
            result["artifact_digest"] = native["webui_digest"] if native else self.digest(json.loads((self.root / "webui.json").read_text("utf-8")))
            result["matches_retained_artifact"] = result["artifact_digest"] == self.expected_artifact
        if native:
            publication_ref=native["publication_ref"]
            assert self.workflow.lifecycle_state("scenario", self.identity)["delivery"]==self.before_delivery
            result["native_authority"]={"current":publication_ref,"prior":self.initial_publication,
                "predecessor":native["seed"]["previous_publication_ref"],"expected":self.expected_publication,
                "same_source_tree":self._files()==self.before_files and not (self.root/"semantic.webui.json").exists(),
                "same_runtime_records":self._records(publication_ref)==self.before_records and self._records(self.initial_publication)==self.before_records}
        return result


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
        self.records = (json.loads((base/"builder-delivery-receipts.json").read_text("utf-8"))
                        if args.resume_native_authoring else [])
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
model_review = None
if args.installed_native_model_review:
    from installed_native_model_review import InstalledNativeModelReview

    model_review = InstalledNativeModelReview(base, target_source, SCENARIO, authority_workflow, authority_projection,
        authority_case_dir, args.installed_native_model_review, ctx)
    evolution = model_review
elif args.installed_native_copy_suggestion:
    from installed_native_copy_suggestion import InstalledNativeCopySuggestion

    evolution = InstalledNativeCopySuggestion(base, target_source, SCENARIO, authority_workflow, authority_projection, ctx)
elif args.installed_native_activity_advice_suggestion:
    from installed_native_activity_advice import InstalledNativeActivityAdvice

    evolution = InstalledNativeActivityAdvice(base, target_source, SCENARIO, authority_workflow, authority_projection,
        authority_case_dir, ctx)
elif args.installed_native_activity_order:
    if args.installed_native_activity_order_suggestion:
        from installed_native_activity_order_suggestion import InstalledNativeActivityOrderSuggestion

        evolution = InstalledNativeActivityOrderSuggestion(base, target_source, SCENARIO, authority_workflow, authority_projection, ctx)
    else:
        from installed_native_activity_order import InstalledNativeActivityOrder

        evolution = InstalledNativeActivityOrder(base, target_source, SCENARIO, authority_workflow, authority_projection)
elif args.installed_native_evolution:
    from installed_native_evolution import InstalledNativeEvolution

    evolution = InstalledNativeEvolution(base, target_source, SCENARIO, authority_workflow, authority_projection)
else:
    evolution = None


class AutomationRetryWitness:
    """Use ordinary owner/worker state with only the model adapter substituted.

    One deterministic authoring invocation writes a real packaged test, then
    real pytest exhausts the initial check allowance. The UI must dispatch the
    exact offered validation-only successor; the adapter refuses another
    authoring invocation. No service, installation or publication is invoked.
    """
    def __init__(self):
        from adaos.services.builder.automation import BuilderAutomationService
        from adaos.services.skill_factory_worker import LocalSkillFactoryWorker
        self.invocations=[]
        self.before=None
        self.first_task=None
        real_factory=BuilderAutomationService.from_context
        def configured(cls, *, background=True):
            # The first authoring adapter is an in-process fixture. A detached
            # worker cannot inherit this injection; keep this run foreground.
            owner=real_factory(background=False)
            assert owner.state_dir.resolve().is_relative_to(base)
            assert owner.dev_scenarios_root.resolve().is_relative_to(base)
            assert owner.dev_skills_root.resolve().is_relative_to(base)
            owner.repo_root=ROOT
            owner.workspace_service.repo_root=ROOT
            owner.materialize_on_completion=False
            owner.codex_usage_reporter=None
            owner.worker_factory=lambda:LocalSkillFactoryWorker(state_dir=owner.state_dir,repo_root=owner.repo_root,
                dev_skills_root=owner.dev_skills_root,dev_scenarios_root=owner.dev_scenarios_root,
                runs_root=owner.runs_root,executor=self.author)
            return owner
        # Isolate the authoring adapter at its existing injection boundary.
        # All SDK reads/decisions/Worker checks still enter the real owner.
        BuilderAutomationService.from_context=classmethod(configured)
        self.owner_type=BuilderAutomationService

    def author(self, *, workspace, prompt, output_dir, **kwargs):
        from adaos.services.skill_factory_worker import CodexRunResult
        self.invocations.append({"workspace_ref":workspace.name,"count":len(self.invocations)+1})
        write_json(base/"retry-authoring-invocations.json",self.invocations)
        assert len(self.invocations)==1,"Retained validation must not call an authoring model"
        assert workspace.resolve().is_relative_to(base)
        test=workspace/"scenarios"/SCENARIO/"tests"/"test_readiness.py"
        test.parent.mkdir(parents=True,exist_ok=True)
        assert not test.exists()
        test.write_text(
            "import json, time\nfrom pathlib import Path\n\ndef test_retained_result():\n"
            "    time.sleep(65)\n"
            "    webui=json.loads((Path(__file__).parent.parent/'webui.json').read_text('utf-8'))\n"
            "    assert webui['ui']['application']['desktop']['pageSchema']['widgets'][0]['id']=='cw-retry-result'\n",
            "utf-8")
        return CodexRunResult(returncode=0,final_message="Added the bounded synthetic readiness check.")

    def start(self):
        from adaos.services.builder.workflow import BuilderWorkflowService
        from adaos.services.resources.prototype import prototype_webui_digest
        if self.before is not None: raise HTTPException(409,detail="Already admitted; observe the original operation")
        owner=self.owner_type.from_context()
        workflow=BuilderWorkflowService.from_context()
        initial=workflow.describe("scenario",SCENARIO)
        assert initial["prototype"]["head_revision"]=="002" and not initial["prototype"]["stable"]
        accepted=workflow.transition("scenario",SCENARIO,"stabilize_prototype",
            actor="user:cw-preview-owner",metadata={"confirmed":True,"revision":"002"})["workflow"]
        assert accepted["prototype"]["stable"]
        self.before={"revision":"002","digest":prototype_webui_digest(reference),
            "prototype":accepted["prototype"],"synthetic_acceptance":True}
        write_json(base/"retry-before.json",self.before)
        result=owner.start_from_execute(object_type="scenario",object_id=SCENARIO,
            confirmed_technical_application_id=SCENARIO,
            implementation_brief="Add a deterministic packaged test for readiness. Preserve the accepted UI.",
            webspace_id="desktop",execution_budget={"max_wall_seconds":600,"max_tokens":20000})
        self.first_task=result["session"]["current_task_id"]
        write_json(base/"retry-start.json",result)
        return {"status":result.get("status"),"source_task_id":self.first_task,"model_adapter":"deterministic_fixture"}

    def receipt(self):
        from adaos.services.builder.workflow import BuilderWorkflowService
        from adaos.services.resources.prototype import prototype_webui_digest
        from hashlib import sha256
        if not self.first_task: return {"status":"not_started"}
        owner=self.owner_type.from_context()
        session=owner.get_session("scenario",SCENARIO)
        session=owner.refresh_session(session)
        first=owner.factory.read_task(self.first_task)
        task=owner.factory.read_task(session["current_task_id"])
        workflow=BuilderWorkflowService.from_context().describe("scenario",SCENARIO)
        run=Path(owner.runs_root)/self.first_task
        report=run/"output/test_report.json"
        test=run/"workspace/scenarios"/SCENARIO/"tests/test_readiness.py"
        # The compact task projection need not hydrate a retained request's
        # immutable artifact. Cross-check the actual worker assignment and
        # the Automation owner's admitted continuation history instead.
        checkpoint=None
        validation_usage=None
        retry_report=None
        if session["current_task_id"]!=self.first_task and task.get("status")=="completed":
            matches=[row for row in session.get("continuation_history",[])
                if row.get("resumed_by_task_id")==session["current_task_id"]]
            assert len(matches)==1
            checkpoint=matches[0]
            assignment=Path(owner.runs_root)/session["current_task_id"]/"input/assignment.json"
            admitted=json.loads(assignment.read_text("utf-8"))["realize_request"]["artifacts"]["continuation_checkpoint"]
            for field in ("source_task_id","failure_id","candidate_digest","source_snapshot_digest",
                          "preflight_digest","model_policy","validation_budget"):
                assert checkpoint[field]==admitted[field]
            validation_usage=session.get("codex_usage_accounting")
            successor_report=Path(owner.runs_root)/session["current_task_id"]/"output/test_report.json"
            if successor_report.is_file():
                retry_report=json.loads(successor_report.read_text("utf-8"))
        result=task.get("result") or {}
        actual=prototype_webui_digest(json.loads((target_source/"webui.json").read_text("utf-8")))
        assert actual==self.before["digest"] and workflow["prototype"]["head_revision"]==self.before["revision"]
        row={"status":session["status"],"current_task_id":session["current_task_id"],"source_task_id":self.first_task,
            "iteration":session["iteration"],"authoring_invocations":len(self.invocations),"retained_source_digest":actual,
            "prototype_revision":self.before["revision"],"failure":session.get("last_failure"),
            "offer":owner.validation_retry_offer(session),"original_failure":first.get("failure_history"),
            "first_report":json.loads(report.read_text("utf-8")) if report.is_file() else None,
            "test_digest":"sha256:"+sha256(test.read_bytes()).hexdigest() if test.is_file() else None,
            "continuation_checkpoint":checkpoint,"execution_strategy":result.get("execution_strategy"),
            "task_status":task.get("status"),"completed_validation":result.get("tests"),
            "retry_report":retry_report,"validation_usage":validation_usage,
            "production_publication":False}
        if task.get("status")=="completed" and session["current_task_id"]!=self.first_task:
            target=Path(owner.runs_root)/session["current_task_id"]/"workspace/scenarios"/SCENARIO/"tests/test_readiness.py"
            assert target.is_file() and target.read_bytes()==test.read_bytes()
            row["same_test_bytes"]=True
        write_json(base/"retry-owner-observation.json",row)
        return row


retry_witness = AutomationRetryWitness() if args.automation_retry_witness else None


async def materialize(revision: str, *, advertise: bool):
    if revision not in revision_sources:
        raise ValueError("Unknown fixture revision")
    target={"schema":"adaos.builder.preview_target.v1","object_type":"scenario","object_id":SCENARIO,
            "scenario_id":SCENARIO,"stage":"prototype","revision":revision,"follow_active":bool(evolution)}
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
        proof=(studio_source_proofs if revision.startswith("EXP-") else authority_source_proofs)[revision]
        assert observed["destination"]["expected_ui_digest"] == proof["materialized_ui_digest"]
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
    if args.pm_rehearsal:
        from adaos.apps.api.tool_bridge import _skill_manager_for_context
        from pm_rehearsal_workbench import install_sandbox_skill

        manager = await _skill_manager_for_context(ctx)
        await asyncio.to_thread(install_sandbox_skill, ctx, manager)
    if args.bound_decision_witness or native_run or retry_witness or args.activity_content_witness or args.activity_layout_installed or evolution:
        from adaos.services.router.service import RouterService
        router_service = RouterService(ctx.bus,base)
        await router_service.start()
    if args.decision_witness:
        decision=NativeOptionReviewWitness() if args.native_option_review_case else DecisionWitness()
        if args.bound_decision_witness:
            preview_address=await materialize("002",advertise=False) if args.bound_preview_witness else None
            decision.materialize_bound_host(preview_address)
            from adaos.services.eventbus import emit
            emit(ctx.bus,"sys.ready",{},"cw.bound-owner-witness")
    if args.resume_native_authoring:
        from adaos.services.builder.generation_authoring import generation_publication_projection
        from adaos.services.builder.workflow import BuilderWorkflowService
        prior=native_authoring.read(native_run/"builder"/"authority-projection.json")
        actual=generation_publication_projection(BuilderWorkflowService.from_context(),publication_ref=prior["publication_ref"])
        assert actual==prior and actual["is_current"], "Resume cannot retarget the retained publication"
        lock=installed.manager.load_lock()
        assert any(slot.release_digest==installed.plans["current"].release.release_digest for slot in lock.slots)
        await asyncio.to_thread(installed.check_files,lock)
        await asyncio.to_thread(installed.check_skills,lock,activate=True)
        host=await webspace_runtime.reload_webspace_from_scenario("desktop",scenario_id=HOST)
        assert host.get("ok") and host.get("accepted") and host.get("scenario_id")==HOST
        native_authoring.write(native_run/"resumed-runtime.json",{"publication_ref":prior["publication_ref"],
            "source_scope":prior["source_scope"],"lock_digest":lock.to_dict()["lock_digest"],"host":host["materialization_identity"],
            "new_inference":False})
    elif installed:
        title = authority_projection["semantic_document"]["title"]["en"] if evolution else None
        if evolution:
            registration = await asyncio.to_thread(evolution.register, preview=preview, title=title)
            write_json(base / "installed-native-evolution-registration.json", registration)
        service.set_active_draft(source_webspace_id="desktop",active_draft_id=None,runtime_scenario_id=SCENARIO,persist_projection=False)
        service.set_selected_project(source_webspace_id="desktop",object_type="scenario",object_id=SCENARIO,
                                     title=title if evolution else "Isolated readiness check" if retry_witness else
                                     authority_projection["semantic_document"]["title"]["ru"] if args.activity_layout_installed else
                                     "Рецепты и покупки (изолированный образец)" if args.activity_adoption_witness else "Conference translation (isolated fixture)",
                                     persist_projection=False)
        await installed.activate("current" if native_run or retry_witness or args.activity_layout_installed or evolution else "previous")
        if args.activity_adoption_witness:
            # Real owner transitions on the stand's synthetic project; no
            # approval, Automation or publication is simulated as success.
            from adaos.services.builder.workflow import BuilderWorkflowService
            workflow = BuilderWorkflowService.from_context()
            request_text = "Хочу планировать меню на неделю и получать один список покупок, чтобы не забывать продукты."
            source_ids = []
            if args.activity_content_witness:
                from adaos.sdk import conversation
                from adaos.services import conversation_store
                topic = conversation.ensure_builder_topic(webspace_id="desktop", scenario_id=SCENARIO,
                    dev_webspace_id=preview, project_id=SCENARIO, title=f"Builder: {SCENARIO}",
                    meta={"artifact_kind":"scenario", "artifact_id":SCENARIO, "context_ref":"scenario:"+SCENARIO})
                assert topic.get("conversation_id") and (topic.get("thread_id") or topic.get("topic_id"))
                thread = topic.get("thread_id") or topic["topic_id"]
                shared = {"conversation_id":topic["conversation_id"], "thread_id":thread,
                    "webspace_id":"desktop", "channel_id":"builder", "owner":"skill:builder_skill", "route_id":"voice_chat"}
                routing = {"active_agent_id":"agent:builder_skill:builder", "active_agent_label":"Builder"}
                turn = conversation_store.append_message(**shared,role="user",text=request_text,
                    meta=routing, idempotency_key="cw-recipe-request")
                reply = conversation_store.append_message(**shared,role="assistant",
                    actor_id="agent:builder_skill:builder",actor_label="Builder",
                    text="Подготовил интерактивный вариант. Можно добавить блюдо и проверить общий список покупок — пока на тестовых данных.",
                    meta=routing,idempotency_key="cw-recipe-prototype-result")
                assert turn and reply
                source_ids = [turn["id"]]
                write_json(base / "activity-dialogue-evidence.json", {"topic":topic,"messages":[turn["id"],reply["id"]],
                    "synthetic_data":True,"model_called":False,"owner_history":True})
            planned = workflow.transition("scenario", SCENARIO, "plan_change_set", metadata={
                "change_set_id": "CH-activity-recipe",
                "request": request_text, "source_message_ids": source_ids,
                "issues": [{"issue_id": identity, "title": title, "lane": "prototype", "acceptance_criteria": [criterion]}
                    for identity, title, criterion in (
                        ("menu", "Планировать блюда на неделю", "Можно добавить блюдо и увидеть его в меню."),
                        ("shopping", "Собирать список покупок", "После добавления блюда список обновляется."),
                        ("mobile", "Пользоваться с телефона", "Меню и покупки доступны на узком экране."))],
            })["workflow"]
            recorded = workflow.transition("scenario", SCENARIO, "prototype_revision_recorded",
                expected_generation=planned["generation"], metadata={"revision": "002", "object_type": "scenario",
                    "prototype_acceptance_required": True})["workflow"]
            assert recorded["prototype"]["head_revision"] == "002" and not recorded["prototype"]["stable"]
            observed = workflow.describe("scenario", SCENARIO)
            assert observed["workflow_description"]["state"] == "prototype_editing"
            write_json(base / "activity-owner-before.json", {
                "generation": recorded["generation"], "revision": "002", "accepted": False,
                "synthetic": True, "state": observed["workflow_description"]["state"]})
    else:
        host=await webspace_runtime.reload_webspace_from_scenario("desktop",scenario_id=HOST)
        if not host.get("ok") or not host.get("accepted") or host.get("scenario_id") != HOST:
            raise RuntimeError("Fixture host materialization failed: "+str(host))
        write_json(base / "host-reload-receipt.json",host)
    if not args.bound_decision_witness and not args.resume_native_authoring and not args.cold_preview:
        await materialize(authority_projection["revision"] if authority_projection else "001" if args.native_case or args.advisory_reference else "002",advertise=True)
    if installed:
        await service.publish_projection("desktop")
    if native_run or evolution:
        from adaos.services.eventbus import emit
        emit(ctx.bus,"sys.ready",{},"cw.installed-native-witness")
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
from adaos.services.browser_assets import static_assets_directory, publish_system_resource_descriptors
from fastapi.staticfiles import StaticFiles
publish_system_resource_descriptors(ctx=ctx)
app.mount("/assets",StaticFiles(directory=str(static_assets_directory(ctx)),check_dir=False),name="isolated-browser-assets")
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
if args.geometry_ticket_witness:
    from adaos.apps.api import development_tickets
    # Actual owner ingress in a new fenced runtime, not a fixture ticket
    # response or a request against an existing development backlog.
    assert development_tickets._get_service().root.resolve().is_relative_to(base)
    app.include_router(development_tickets.router,prefix='/api/development-tickets')
if native_resource_binding is not None or native_directory_bindings is not None:
    # Real production resource ingress, not a fixture-specific read or write
    # response. The copied immutable publication owns these local records.
    from adaos.apps.api import resources
    app.include_router(resources.router,prefix='/api/resources')
if installed or args.pm_rehearsal:
    from adaos.apps.api import tool_bridge
    app.include_router(tool_bridge.router,prefix='/api')
if args.activity_content_witness or args.activity_layout_installed or evolution:
    # The normal read/notification/subnet APIs are needed by the actual
    # conversation and edition widgets. The stand's network remains fenced.
    from adaos.apps.api import notifications, subnet_api, root_endpoints
    app.include_router(notifications.router,prefix='/api')
    app.include_router(subnet_api.router,prefix='/api')
    app.include_router(root_endpoints.router)

    @app.post('/api/admin/root_mcp/call', dependencies=[Depends(require_token)])
    async def isolated_lifecycle_read(request:Request):
        """The stand mirrors only the exact production read ingress it needs.

        Never import the full API server (which loads the workstation's
        dotenv) or fabricate an Application lifecycle. The real root tool
        policy, handler and Core SDK read run behind the authenticated
        isolated actor, with a closed synthetic source and read-only scope.
        """
        from adaos.services.policy.caller import SubjectRef, verified_caller
        from adaos.services.root_mcp.service import invoke_tool
        actor=getattr(request.state,"adaos_verified_caller",None)
        if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
            raise HTTPException(403)
        body=await request.json()
        arguments=body.get('arguments') or {}
        tool_id=body.get('tool_id')
        source_read=(tool_id=='applications.lifecycle.source' and
                     arguments=={'source_kind':'scenario','source_id':SCENARIO,'webspace_id':'desktop'})
        event_clock=(tool_id=='applications.lifecycle.events' and arguments=={'limit':1})
        if body.get('dry_run') is not True or not (source_read or event_clock):
            raise HTTPException(403,detail='Only the exact isolated lifecycle read is admitted')
        scope={'subnet_id':SUBNET,'target_id':'hub:'+SUBNET}
        with verified_caller(actor):
            response=await asyncio.to_thread(invoke_tool,tool_id,arguments=arguments,
                actor='user:cw-preview-owner',auth_method='root_token',dry_run=True,scope=scope,
                request_id=body.get('request_id'),trace_id=body.get('trace_id'),auth_context={
                    'method':'root_token','actor':'user:cw-preview-owner','local_control_authenticated':True,
                    'capabilities':['applications.read'],'grant_source':'local_owner_tool_allowlist',
                    'allowed_target_ids':[scope['target_id']],'subnet_id':SUBNET})
        result={'ok':response.ok,'scope':scope,'response':response.to_dict()}
        write_json(base/('activity-lifecycle-read.json' if source_read else 'activity-lifecycle-clock.json'),result)
        return result


@app.post('/fixture/activity-stage/{target}', dependencies=[Depends(require_token)])
async def activity_stage(target:str, request:Request):
    """Exercise one isolated synthetic owner journey; no real model/installation/publication.

    Browser observations are supplied only after actual wide/compact Preview
    checks. Later worker/candidate outcomes are deliberately synthetic owner
    records, not claims that a worker or Application lifecycle was executed.
    """
    if not args.activity_content_witness or target not in {'build','failure','verification','release'}:
        raise HTTPException(404)
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.activity_projection import project_builder_activity
    from adaos.services.resources.prototype import prototype_webui_digest
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403)
    body=await request.json()
    workflow=BuilderWorkflowService.from_context()
    def read():return workflow.describe('scenario',SCENARIO)
    def advance(action, metadata):
        observed=read()
        return workflow.transition('scenario',SCENARIO,action,actor='fixture:activity-content',
            expected_generation=observed['generation'], metadata=metadata)['workflow']
    with verified_caller(actor),verified_invocation(request_id='cw-activity-'+target,idempotency_key=None,webspace_id='desktop'):
        before=read()
        observed=project_builder_activity(before,subject_ref='scenario:'+SCENARIO)
        if body.get('expected_generation')!=before['generation']:
            raise HTTPException(409,detail='Journey owner changed')
        if target=='build':
            if observed['current_ref']!='prototype' or before['prototype'].get('stable'):
                raise HTTPException(409,detail='Exact Prototype is not awaiting review')
            # The browser sees the stage-enriched materialization. Derive it
            # independently from this exact immutable source, then verify the
            # actual committed Preview receipt. Acceptance remains pinned to
            # the authored digest; these identities are not interchangeable.
            raw,revision,raw_digest=workflow._prototype_webui_snapshot('scenario',SCENARIO)
            assert revision=='002' and raw==reference and raw_digest==prototype_webui_digest(reference)
            enriched=copy.deepcopy(raw)
            application=enriched['ui']['application']
            page=application['desktop']['pageSchema']
            page['title']=f'proto:{revision} '+str(page.get('title') or SCENARIO).strip()
            markers={'releaseStage':'ALPHA','releaseStageSource':'builder_materialization',
                'materialization':{'stage':'prototype','revision':revision,'sourceSpace':'dev'}}
            page['_adaos']={**(page.get('_adaos') or {}),**markers}
            for modal in (application.get('modals') or {}).values():
                owner=(modal.get('_adaos') or {}).get('component')
                if not owner or owner=={'type':'scenario','id':SCENARIO}:
                    modal['_adaos']={**(modal.get('_adaos') or {}),**markers}
            materialized_digest=prototype_webui_digest(enriched)
            destination=receipts[-1]['observed']['destination']
            if (destination['expected_revision']!=revision or destination['expected_scenario_id']!=SCENARIO
                    or materialized_digest!=destination['expected_ui_digest'] or body.get('observed_ui_digest')!=materialized_digest):
                raise HTTPException(409,detail='Browser checked another Prototype')
            write_json(base/'activity-prototype-source-proof.json',{'scenario':SCENARIO,'revision':revision,
                'authored_digest':raw_digest,'materialized_digest':materialized_digest,'exact_destination':destination})
            behavior=[{'id':'render.ready','status':'passed','evidence_refs':['browser:cw-activity-recipe-wide']},
                {'id':'recipe.menu.add','status':'passed','evidence_refs':['browser:cw-activity-recipe-local-add']},
                {'id':'recipe.shopping','status':'passed','evidence_refs':['browser:cw-activity-recipe-shopping']}]
            visuals=[{'breakpoint':'wide','viewport':{'width':1440,'height':960},'status':'passed','evidence_ref':'browser:cw-activity-recipe-wide'},
                {'breakpoint':'compact','viewport':{'width':390,'height':844},'status':'passed','evidence_ref':'browser:cw-activity-recipe-compact'}]
            reviewer={'kind':'agent','id':'agent:cw-activity-qualification','delegated_by':'user:cw-preview-owner'}
            proof=workflow.stage_prototype_review_evidence('scenario',SCENARIO,reviewer=reviewer,
                behavior_checks=behavior,visual_checks=visuals,expected_generation=before['generation'],
                expected_change_id=before['change']['change_id'],expected_revision=before['prototype']['head_revision'],
                expected_webui_digest=raw_digest)
            workflow.accept_prototype('scenario',SCENARIO,reviewer=reviewer,
                behavior_checks=behavior,visual_checks=visuals,expected_generation=before['generation'],review_evidence_ref=proof['ref'])
        elif target=='failure':
            if observed['current_ref']!='build' or before['automation'].get('status') not in {'not_started','working'}:
                raise HTTPException(409,detail='Creation is not waiting to start')
            advance('automation_started',{'task_id':'task.cw-activity-failed','confirmed':True})
            advance('automation_failed',{'task_id':'task.cw-activity-failed','error':'Синтетическая ошибка: проверка сохранения не завершилась.'})
        elif target=='verification':
            if observed['current_ref']!='build' or before['automation'].get('status')!='failed':
                raise HTTPException(409,detail='Observe the failed synthetic attempt first')
            advance('automation_started',{'task_id':'task.cw-activity-recovery','confirmed':True})
            # This specific fixture records only the process event. The UI
            # cannot interpret it as independent test or runtime acceptance.
            advance('automation_completed',{'task_id':'task.cw-activity-recovery','version':'0.1.0'})
        elif target=='release':
            if observed['current_ref']!='try' or before['automation'].get('status')!='completed':
                raise HTTPException(409,detail='Observe Verification before release')
            digest=prototype_webui_digest(reference)
            # Exercise the workflow's exact immutable-candidate fence only.
            # No Application owner, package installation or public channel is
            # fabricated; the Desktop must still report them as unavailable.
            advance('checkpoint_recorded',{'confirmed':True,'change_id':'cw-content-checkpoint','package_digest':digest,'source_revision':'c'*40})
            advance('candidate_preparation_started',{'confirmed':True,'activity_attempt_id':'cw-synthetic-trial'})
            advance('candidate_prepared',{'candidate_id':'cw-synthetic-recipe-candidate','release':SCENARIO+'@0.1.0',
                'release_digest':digest,'package_digest':digest})
            advance('candidate_accepted',{'candidate_id':'cw-synthetic-recipe-candidate','candidate_digest':digest})
        after=read(); result=project_builder_activity(after,subject_ref='scenario:'+SCENARIO)
        expected={'build':'build','failure':'build','verification':'try','release':'release'}[target]
        assert result['current_ref']==expected
        receipt={'target':target,'generation_before':before['generation'],'activity':result,
            'synthetic_owner_records':True,'actual_worker_execution':False,'real_human_acceptance':False,'publication':False}
        write_json(base/f'activity-stage-{target}.json',receipt)
        return receipt

@app.post('/fixture/automation-retry/start', dependencies=[Depends(require_token)])
def start_automation_retry(request:Request):
    if not retry_witness: raise HTTPException(404)
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403)
    with verified_caller(actor),verified_invocation(request_id="cw-retry-start",idempotency_key="cw-retry-start",webspace_id="desktop"):
        try: return retry_witness.start()
        except Exception:
            import traceback
            traceback.print_exc()
            raise


@app.get('/fixture/automation-retry/receipt', dependencies=[Depends(require_token)])
def automation_retry_receipt(request:Request):
    if not retry_witness: raise HTTPException(404)
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403)
    try:
        with verified_caller(actor),verified_invocation(request_id="cw-retry-observe",idempotency_key=None,webspace_id="desktop"):
            return retry_witness.receipt()
    except Exception:
        import traceback
        traceback.print_exc()
        raise


@app.get('/fixture/preview-observation', dependencies=[Depends(require_token)])
def observation(): return copy.deepcopy(advertised)

@app.get('/fixture/cold-preview', dependencies=[Depends(require_token)])
def cold_preview_observation():
    if not args.cold_preview:
        raise HTTPException(404)
    from adaos.services.builder.workflow import BuilderWorkflowService
    workflow=BuilderWorkflowService.from_context().describe("scenario",SCENARIO)
    return {"observation":service.preview_inspection("desktop",SCENARIO),
            "target":service.get_workspace_binding("desktop").get("preview_target"),
            "owner":{key:workflow[key] for key in ("generation","prototype","automation","delivery")},
            "fixture_materializations":len(receipts)}

@app.get('/fixture/native-activity-proof', dependencies=[Depends(require_token)])
def native_activity_proof():
    if native_activity_verdict is None: raise HTTPException(404)
    return copy.deepcopy(native_activity_verdict)

@app.get('/fixture/advisory-proof', dependencies=[Depends(require_token)])
def advisory_proof():
    if advice_proof is None: raise HTTPException(404)
    return copy.deepcopy(advice_proof)

@app.get('/fixture/native-resource-records', dependencies=[Depends(require_token)])
def native_resource_records():
    # Read only, for the independent browser oracle. Only the ordinary
    # rendered resource command can change the isolated records.
    if native_resource_binding is None: raise HTTPException(404)
    from adaos.services.resources.prototype import PrototypeResourceService
    from adaos.services.builder.generation_authoring import generation_publication_projection
    projection = generation_publication_projection(authority_workflow,publication_ref=native_resource_binding["publication_ref"])
    assert projection["is_current"] and projection["revision"] == native_resource_binding["revision"]
    snapshot = PrototypeResourceService(state_dir=authority_workflow.state_dir).snapshot(native_resource_binding["resource_type"])
    assert snapshot and snapshot["bundle_digest"] == native_resource_binding["bundle_digest"]
    return {**native_resource_binding,"generation":snapshot["generation"],"records":copy.deepcopy(snapshot["records"])}

@app.get('/fixture/native-directory-records', dependencies=[Depends(require_token)])
def native_directory_records():
    if native_directory_bindings is None: raise HTTPException(404)
    from adaos.services.resources.prototype import PrototypeResourceService
    from adaos.services.builder.generation_authoring import generation_publication_projection
    projection=generation_publication_projection(authority_workflow,publication_ref=authority_projection["publication_ref"])
    assert projection==authority_projection and projection["is_current"]
    resources=PrototypeResourceService(state_dir=authority_workflow.state_dir)
    result={}
    for identity,binding in native_directory_bindings.items():
        snapshot=resources.snapshot(binding["resource_type"])
        assert snapshot and snapshot["bundle_digest"]==binding["bundle_digest"]
        result[identity]={**binding,"generation":snapshot["generation"],"records":copy.deepcopy(snapshot["records"])}
    return result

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

@app.post('/fixture/studio/{option}', dependencies=[Depends(require_token)])
async def stage_studio(option:str, experiment_id:str|None=None):
    experiment=studio_experiment
    if args.activity_layout_experiment and experiment_id:
        experiment=studio.inspect(experiment_id)
        assert experiment["activity_layout_source_ref"]==authority_projection["publication_ref"]
    if not experiment or option not in {"result","dialogue"}:
        raise HTTPException(404)
    staged=studio.stage(experiment["experiment_id"],option)
    revision=staged["revision"]
    record=studio.read_staged_revision(SCENARIO,revision)
    original=authority_projection["webui"]
    assert record["before_webui"]==original
    expected=copy.deepcopy(original)
    layout=expected["ui"]["application"]["desktop"]["pageSchema"]["layout"]
    sizes=[]
    for shape in (layout,*layout.get("variants",[])):
        if {"result","dialogue"} <= {row["id"] for row in shape["regions"]}:
            size=next(row["size"] for row in shape["regions"] if row["id"]=="dialogue")
            size["preferredPx"]=max(size["minPx"],min(size.get("maxPx",1600),
                size["preferredPx"]+(-60 if option=="result" else 120)))
            sizes.append(size["preferredPx"])
    assert record["after_webui"]==expected and record["locale_dictionaries"]==authority_projection["locale_dictionaries"]
    owner_after=authority_workflow.describe("scenario",SCENARIO)
    for key in ("generation","prototype","automation","delivery"):
        assert owner_after[key]==owner_before_studio[key], "Preview exploration changed the owning workflow"
    revision_sources[revision]=expected
    proof={"experiment_id":experiment["experiment_id"],"option":option,"revision":revision,
        "base_publication_ref":authority_projection["publication_ref"],"base_revision":authority_projection["revision"],
        "candidate_digest":record["patch"]["candidate_digest"],"authored_unchanged":True,"dialogue_widths":sizes,
        "accepted_before":bool(owner_before_studio["prototype"]["stable"]),
        "retained_acceptance_digest":(owner_before_studio["prototype"].get("acceptance") or {}).get("digest"),
        "materialized_ui_digest":expected_presentation_digest(expected,record["locale_dictionaries"],revision)}
    studio_source_proofs[revision]=proof
    await materialize(revision,advertise=True)
    write_json(base / "studio-source-proofs.json",studio_source_proofs)
    return proof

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
    "authority_publication":copy.deepcopy(authority_source_proofs.get(
        receipts[-1]["observed"]["destination"]["expected_revision"])),
    "studio_revision":copy.deepcopy(studio_source_proofs.get(receipts[-1]["observed"]["destination"]["expected_revision"])),
    "authority_head":(authority_workflow.describe("scenario",SCENARIO)["prototype"]["head_revision"]
        if authority_projection else None)}

@app.post('/fixture/builder-delivery/{mode}', dependencies=[Depends(require_token)])
async def builder_delivery(mode:str):
    if not installed or mode not in {"failed-upgrade", "upgrade"}:
        raise HTTPException(404)
    return await installed.activate("current",fail_health=mode=="failed-upgrade")

@app.get('/fixture/builder-delivery', dependencies=[Depends(require_token)])
def builder_delivery_receipts():
    if not installed: raise HTTPException(404)
    return {"records":installed.records,"current_lock":installed.manager.load_lock().to_dict()}


@app.get('/fixture/installed-native-evolution', dependencies=[Depends(require_token)])
def installed_native_evolution_receipt():
    if evolution is None or model_review is not None:
        raise HTTPException(404)
    return evolution.receipt()


@app.get('/fixture/installed-native-model-review', dependencies=[Depends(require_token)])
def installed_native_model_review_receipt():
    if model_review is None:
        raise HTTPException(404)
    return model_review.receipt()


@app.get('/fixture/installed-native-model-review/parameters', dependencies=[Depends(require_token)])
def installed_native_model_review_parameters():
    if model_review is None:
        raise HTTPException(404)
    return model_review.parameters()

@app.post('/fixture/native-authoring/{case}', dependencies=[Depends(require_token)])
def submit_installed_native(case:str,request:Request):
    """A reviewed synthetic task through the ordinary installed SDK adapter."""
    if not native_run or case not in {"builder","pm"} or not installed:
        raise HTTPException(404)
    lock=installed.manager.load_lock()
    assert any(row.release_digest==installed.plans["current"].release.release_digest for row in lock.slots)
    identity="cw_native_"+case
    directory=native_run/case
    if directory.exists(): raise HTTPException(409,detail="Native turn already admitted; observe, never resubmit")
    binding=service.get_workspace_binding("desktop")
    target=binding.get("preview_target") or {}
    if (target.get("scenario_id")!=identity or not target.get("follow_active")
            or target.get("stage")!="prototype"):
        raise HTTPException(409,detail="Select this exact fresh project's follow-active Prototype in installed Builder")
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.authoring_scope import resolve_authoring_scope
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    from adaos.sdk.builder import prototype as sdk
    from adaos.sdk.io.context import io_meta
    from adaos.services import conversation_store
    from adaos.services.builder.dialogue_ingress import route_thread
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403,detail="Isolated node-owner credential required")
    workflow=BuilderWorkflowService.from_context()
    # Use the actual selected logical Project, not its same-named primary
    # Scenario. The frozen Project manifest is part of the authoring fence.
    selected=binding.get("selection") or {}
    assert selected.get("object_type")=="project" and selected.get("object_id")==identity
    assert selected.get("primary_ref")=="scenario:"+identity
    logical_ref=selected["ref"]
    scope=resolve_authoring_scope(workflow,logical_ref)
    assert scope["object_type"]=="scenario" and scope["object_id"]==identity and scope["manifest_digest"]
    initial=workflow.describe("scenario",identity)
    assert not initial["prototype"].get("publication_ref") and not initial["prototype"]["stable"]
    directory.mkdir(exist_ok=False)
    intent, brief=native_authoring.reviewed_task(case,logical_ref)
    statement=native_authoring.TASKS[case]["instruction"].replace("Create a fixture-only","Compose this selected prototype as a fixture-only",1)
    request_id="cw-installed:"+native_run.name+":"+case
    previous=initial.get("change_set") or {}
    plan={"change_set_id":"cw-installed-reviewed","request":statement,"prototype_acceptance_required":True,
        "issues":[{"issue_id":"workspace","title":"Reviewed workbench","lane":"prototype",
            "acceptance_criteria":[item[1] for item in native_authoring.TASKS[case]["acceptance"]]}]}
    if previous.get("change_set_id"):
        plan["supersedes_change_set_id"]=previous["change_set_id"]
    # Match ordinary tool ingress: a verified node-owner credential has no
    # purpose-bound skill/webspace bearer scope. The actual skill manager and
    # SDK still admit its permissions. Never broaden a scoped credential.
    with verified_caller(actor):
        with verified_invocation(request_id=request_id,idempotency_key=request_id,webspace_id="desktop",
                                 conversation_actor_id=actor.ref()):
            planned=workflow.transition("scenario",identity,"plan_change_set",metadata=plan,
                actor="user:cw-preview-owner",expected_generation=initial["generation"])["workflow"]
            native_authoring.write(directory/"setup.json",{"before":initial,"planned":planned,"binding":binding,
                "lock_digest":lock.to_dict()["lock_digest"],"interface_context":brief["interface_context"],
                "frozen_authoring_scope":scope})
            metadata={"builder_selected_target":{"object_type":selected["object_type"],"object_id":selected["object_id"]},
                "builder_change_ref":"change:"+plan["change_set_id"],"builder_ai_resource_ref":"ai-resource:personal-chatgpt",
                "builder_ai_expected_binding":native_provider.binding_ref(),
                "builder_subscription_output_policy":"provider_default","builder_llm_model":"gpt-6.2-sol",
                "builder_llm_reasoning_effort":"low","builder_llm_output_mode":"semantic_v2",
                "builder_semantic_edit_mode":"full_candidate","builder_semantic_context_mode":"replace",
                "builder_generation_run_protocol":"v1","builder_task_pipeline":"1","builder_interpretation_output_mode":"typed",
                "builder_context_strategy":"full","builder_context_retrieval":"inline",
                "builder_provider_call_limit":2,"builder_candidate_repair_limit":0,
                "message_id":request_id}
            try:
                # The normal Router owns this active conversation pointer and
                # the project topic. Pass its actual ingress context, not an
                # invented message/acceptance or an unscoped background turn.
                pointer=conversation_store.get_dialog_channel("desktop","builder")
                assert pointer and pointer["owner"]=="skill:builder_skill" and pointer["conversation_id"]
                ingress={"webspace_id":"desktop","io_type":"api","locale":"en",
                    "conversation_id":pointer["conversation_id"],"builder_selected_target":{
                        "object_type":selected["object_type"],"object_id":selected["object_id"]}}
                requested=selected.get("context_thread_id")
                topic=route_thread("desktop",pointer["conversation_id"],requested,ingress)
                assert topic in {"prompt-project:project:"+identity,"prompt-project:scenario:"+identity},topic
                ingress["thread_id"]=topic
                metadata.update(conversation_id=pointer["conversation_id"],thread_id=topic)
                native_authoring.write(directory/"ingress.json",{"conversation_id":pointer["conversation_id"],
                    "thread_id":topic,"owner":pointer["owner"],"requested_thread":requested})
                with io_meta(ingress):
                    result=sdk.submit_request(statement,webspace_id="desktop",locale="en",
                        interface_context=brief["interface_context"],metadata=metadata,source_kind="api",
                        auto_apply=True,timeout_seconds=540)
                native_authoring.write(directory/"submission.json",result)
                assert result["sdk"]["intent"]["scope"]["project_ref"]==logical_ref
            except Exception as exc:
                native_authoring.write(directory/"submission-failure.json",{"error":type(exc).__name__,"detail":str(exc)})
                raise
    return {"ok":result.get("ok"),"status":result.get("status"),"session_id":result.get("session_id"),
        "scenario_id":result.get("scenario_id"),"execution_adapter":(result.get("sdk") or {}).get("execution_adapter"),
        "message":result.get("message"),"llm_job":result.get("llm_job")}

@app.post('/fixture/native-authoring/{case}/deliver', dependencies=[Depends(require_token)])
def deliver_installed_native(case:str,request:Request):
    if not native_run or case not in {"builder","pm"} or not (native_run/case/"authority-projection.json").is_file():
        raise HTTPException(404)
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    from adaos.sdk.builder import preview as sdk_preview
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403,detail="Isolated node-owner credential required")
    directory=native_run/case
    prior=native_authoring.read(directory/"authority-projection.json")
    request_id="cw-installed-deliver:"+case
    try:
        with verified_caller(actor), verified_invocation(request_id=request_id,idempotency_key=request_id,webspace_id="desktop"):
            result=sdk_preview.deliver_generation_publication(publication_ref=prior["publication_ref"],source_webspace_id="desktop")
    except Exception as exc:
        native_authoring.write(directory/"delivery-retry-failure.json",{"error":type(exc).__name__,"detail":str(exc)})
        raise
    native_authoring.write(directory/"delivery-retry.json",result)
    return result


@app.get('/fixture/native-authoring/{case}', dependencies=[Depends(require_token)])
def observe_installed_native(case:str,request:Request):
    if not native_run or case not in {"builder","pm"} or not (native_run/case).is_dir():
        raise HTTPException(404)
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.generation_authoring import generation_publication_projection
    from adaos.services.builder.prototype_publications import PrototypePublications
    from adaos.services.policy.caller import verified_caller, SubjectRef
    from adaos.services.policy.invocation import verified_invocation
    from adaos.sdk.builder import prototype as sdk
    identity="cw_native_"+case
    directory=native_run/case
    submission=native_authoring.read(directory/"submission.json") if (directory/"submission.json").is_file() else {}
    workflow=BuilderWorkflowService.from_context()
    actor=getattr(request.state,"adaos_verified_caller",None)
    if not getattr(request.state,"adaos_owner_node_credential",False) or actor!=SubjectRef("user","cw-preview-owner"):
        raise HTTPException(403,detail="Isolated node-owner credential required")
    attempt=None
    if submission.get("session_id"):
        adapter=(submission.get("sdk") or {}).get("execution_adapter")
        assert adapter=="personal_chatgpt_prototype.v1"
        try:
            with verified_caller(actor):
                with verified_invocation(request_id="cw-installed-observe:"+case,idempotency_key=None,webspace_id="desktop"):
                    attempt=sdk.candidate_status(submission["session_id"],webspace_id="desktop",
                                                 execution_adapter=adapter)
            native_authoring.write(directory/"candidate-observation.json",attempt)
        except Exception as exc:
            native_authoring.write(directory/"candidate-observation-failure.json",{
                "error":type(exc).__name__,"detail":str(exc)})
            raise
    current=workflow.describe("scenario",identity)
    ref=current["prototype"].get("publication_ref")
    if not ref:
        return {"status":"not_published","phase":current["active_phase"],"generation":current["generation"],
            "submission_status":submission.get("status"),"attempt":attempt}
    exact=generation_publication_projection(workflow,publication_ref=ref)
    assert exact["is_current"] and exact["project_ref"]=="scenario:"+identity
    setup=native_authoring.read(directory/"setup.json")
    assert exact["source_scope"]==setup["frozen_authoring_scope"]
    retained=PrototypePublications(workflow.state_dir).load(ref)
    verdict=native_authoring.oracle(case,retained["compiled"],exact["prototype_brief"])
    observation=service.preview_inspection("desktop",identity)
    result={"status":"published_prototype","artifact":{key:exact[key] for key in ("publication_ref",
        "project_ref","revision","webui_digest","semantic_digest","source_scope","is_current")},
        "oracle":verdict,"preview":observation,"acceptance_required":current["prototype"]["acceptance_required"],
        "accepted":current["prototype"]["stable"],"execution_adapter":(submission.get("sdk") or {}).get("execution_adapter")}
    native_authoring.write(directory/"authority-projection.json",exact)
    native_authoring.write(directory/"owner-result.json",result)
    return result

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=args.port,log_level='warning')
