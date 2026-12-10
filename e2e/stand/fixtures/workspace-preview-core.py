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
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--runtime-dir", required=True, type=Path)
parser.add_argument("--port", required=True, type=int)
parser.add_argument("--client-origin", required=True)
parser.add_argument("--browser-runtime-port", required=True, type=int, choices=(8777, 8778),
                    help="Logical admitted local authority exposed only through the isolated browser proxy")
args = parser.parse_args()
if args.port in (8777, 8778, 3030):
    parser.error("Do not listen on the developer runtime/Client ports")
base = args.runtime_dir.resolve()
if base.exists() and any(base.iterdir()):
    parser.error("Use a new isolated runtime directory")
base.mkdir(parents=True, exist_ok=True)
TOKEN = "fixture-workspace-preview"
SUBNET = "cw-preview-subnet"
SCENARIO = "builder_reference"
HOST = "cw_preview_host"
os.environ.update(ADAOS_BASE_DIR=str(base), ADAOS_TOKEN=TOKEN, ADAOS_CREDENTIAL_VAULT_BACKEND="file",
                  ENV_TYPE="dev", ADAOS_ZONE_ID="lo", ADAOS_SUBNET_ID=SUBNET, ADAOS_TESTING="1",
                  ADAOS_RUNTIME_TRANSITION_ROLE="active", ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED="1")
from adaos.apps.bootstrap import init_ctx
from adaos.services.settings import Settings
ctx = init_ctx(Settings(base_dir=base, env_type="dev", profile="test", owner_id="cw-preview-owner", subnet_id=SUBNET,
                        skills_monorepo_url=None, scenarios_monorepo_url=None,
                        api_base=f"http://127.0.0.1:{args.port}", app_base=args.client_origin))
assert Path(ctx.paths.state_dir()).is_relative_to(base)
from adaos.services.node_config import NodeConfig, save_config
save_config(NodeConfig(node_id="cw-preview-node", subnet_id=SUBNET, role="hub", token=TOKEN), ctx=ctx)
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
target_source = scenario(ctx.paths.dev_scenarios_dir(), SCENARIO, reference)
changed = plain_page(SCENARIO,[{"id":"different-revision-only","type":"static.markdown","area":"main","inputs":{"markdown":"This is the independently selected newer revision."}}])
for revision, webui in (("002", reference), ("003", changed)):
    write_json(target_source / "ui_revisions" / (revision + ".json"), {"schema":"adaos.builder.ui_revision.v1",
        "scenario_id":SCENARIO,"revision":revision,"after_webui":webui})
(target_source / "ui_revisions/current.txt").write_text("002\n", encoding="utf-8")
host_webui = plain_page(HOST,[{"id":"host-title","type":"static.markdown","area":"main","inputs":{"markdown":"# Isolated exact Preview witness"}},
    {"id":"host-preview","type":"visual.workspacePreview","area":"main","inputs":{"minHeight":640},
     "dataSource":{"kind":"api","url":"/fixture/preview-observation","method":"GET","cacheTtlMs":0}}])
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


async def materialize(revision: str, *, advertise: bool):
    if revision not in {"002", "003"}:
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
    if advertise:
        advertised.clear();advertised.update(observed)
    receipt={"observed":copy.deepcopy(observed),"materializer":result["materialization_identity"],
             "rebuild":webspace_runtime.describe_webspace_rebuild_state(preview)["builder_preview_receipt"]}
    receipts.append(receipt)
    write_json(base / "preview-receipts.json",receipts)
    return observed


@asynccontextmanager
async def lifespan(app):
    await gateway.start_y_server()
    host=await webspace_runtime.reload_webspace_from_scenario("desktop",scenario_id=HOST)
    if not host.get("ok") or not host.get("accepted") or host.get("scenario_id") != HOST:
        raise RuntimeError("Fixture host materialization failed: "+str(host))
    write_json(base / "host-reload-receipt.json",host)
    await materialize("002",advertise=True)
    yield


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

@app.get('/fixture/preview-observation', dependencies=[Depends(require_token)])
def observation(): return copy.deepcopy(advertised)

@app.post('/fixture/revision/{revision}', dependencies=[Depends(require_token)])
async def revision(revision:str, advertise:bool=False):
    try: return await materialize(revision,advertise=advertise)
    except ValueError as error: raise HTTPException(400,detail=str(error)) from error

@app.get('/fixture/receipts', dependencies=[Depends(require_token)])
def receipt_read(): return {"receipts":copy.deepcopy(receipts),"source_home":index.get_workspace("desktop").home_scenario,
    "preview_target":service.get_workspace_binding("desktop").get("preview_target")}

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=args.port,log_level='warning')
