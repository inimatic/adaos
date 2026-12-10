"""Qualify the real Prototype evidence/acceptance gate on retained native output.

Only a copied isolated authority store and actual passing browser receipts are
accepted. The human-kind reviewer below is an explicitly synthetic test actor,
not a real product decision, customer acceptance, or delivery authorization.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import struct
from pathlib import Path

from adaos.services.builder.generation_authoring import generation_publication_projection
from adaos.services.builder.workflow import BuilderWorkflowError, BuilderWorkflowService
from adaos.services.context_control import ContextControlService


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest_file(path):
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def rejected(fn):
    try:
        fn()
    except BuilderWorkflowError as error:
        return str(error)
    raise AssertionError("An unreviewed/stale operation was admitted")


def expected_installed_preview_digest(projection, label):
    """Independently reproduce only the declared display/stage overlay."""
    from adaos.services.resources.prototype import prototype_webui_digest
    enriched=copy.deepcopy(projection["webui"])
    dictionaries=projection["locale_dictionaries"]
    def localize(node):
        if isinstance(node,list):
            for item in node: localize(item)
        elif isinstance(node,dict):
            for field,item in node.items():
                if field in {"dataSource","actions","initialState","params","dictionary"}: continue
                if (field.endswith("_i18n") and isinstance(item,dict) and isinstance(item.get("key"),str)
                        and set(item)<={"key","fallback","params","translations"}):
                    translations=dict(item.get("translations") or {})
                    for locale in ("en","ru"):
                        value=dictionaries.get(locale,{}).get(item["key"])
                        if isinstance(value,str) and value.strip(): translations.setdefault(locale,value)
                    if translations: item["translations"]=translations
                else: localize(item)
    localize(enriched)
    app=enriched["ui"]["application"]
    page=app["desktop"]["pageSchema"]
    assert page["widgets"] and isinstance(label,str) and label.strip()
    page["title"]=label.strip()
    marks={"releaseStage":"ALPHA","releaseStageSource":"builder_materialization",
           "materialization":{"stage":"prototype","revision":projection["revision"],"sourceSpace":"dev"}}
    page["_adaos"]={**(page.get("_adaos") or {}),**marks}
    scenario=projection["project_ref"].partition(":")[2]
    for modal in (app.get("modals") or {}).values():
        owner=(modal.get("_adaos") or {}).get("component")
        if not owner or owner=={"type":"scenario","id":scenario}: modal["_adaos"]={**(modal.get("_adaos") or {}),**marks}
    return prototype_webui_digest(enriched)


def qualify(authority_case: Path, browser_case: Path, target: Path, *, installed_runtime=None, preview_label=None):
    for path in (authority_case, target):
        assert ".tmp" in path.parts or "tmp" in path.parts, "Only the managed qualification task"
    assert "e2e" in browser_case.parts and "artifacts" in browser_case.parts
    projection=read(authority_case/"authority-projection.json")
    assert projection["is_current"]
    case=projection["project_ref"].partition(":")[2]
    assert case in {"cw_native_builder","cw_native_pm","cw_native_museum"}
    revision=projection["revision"]
    target.mkdir(parents=True,exist_ok=False)
    projects=None
    if installed_runtime is not None:
        assert (".tmp" in installed_runtime.parts or "tmp" in installed_runtime.parts)
        assert installed_runtime.is_relative_to(authority_case.parents[3]),"Use the same managed synthetic task"
        assert projection["source_scope"]["project_ref"]=="project:"+case and preview_label
        # Copy only the authority records and this object's source, not the
        # runtime signing key, account or service credentials. The live
        # isolated process must already have stopped.
        state=target/"authority-state"
        state.mkdir()
        for name in ("builder","context_control","resources"):
            source=installed_runtime/"state"/name
            if source.is_dir(): shutil.copytree(source,state/name)
        source=installed_runtime/"dev"/"cw-preview-subnet"
        for directory,name in (("scenarios","authority-scenarios"),("projects","authority-projects")):
            (target/name).mkdir()
            shutil.copytree(source/directory/case,target/name/case)
        (target/"authority-skills").mkdir()
        projects=target/"authority-projects"
    else:
        for name in ("authority-state","authority-scenarios","authority-skills"):
            shutil.copytree(authority_case/name,target/name)
    write(target/"authority-projection.json",projection)
    workflow=BuilderWorkflowService(target/"authority-skills",target/"authority-scenarios",
                                    state_dir=target/"authority-state",dev_projects_root=projects)
    assert generation_publication_projection(workflow,publication_ref=projection["publication_ref"])==projection
    before=workflow.describe("scenario",case)
    assert before["prototype"]["acceptance_required"] and not before["prototype"]["stable"]
    assert before["prototype"]["acceptance"] is None
    receipt_path=browser_case/"receipt.json"
    receipt=read(receipt_path)
    assert receipt["ok"] and not receipt["errors"]
    captures=[]
    for width,height,breakpoint in ((1440,960,"wide"),(390,844,"compact")):
        live=[row for row in receipt["checks"] if row["check"]=="live_exact_interactive_preview"
            and row["width"]==width and row["child"]["revision"]==revision]
        assert len(live)==1
        proof=live[0]["installedAuthority" if installed_runtime else "authority"]
        if installed_runtime:
            assert proof["source_scope"]==projection["source_scope"]
            expected=expected_installed_preview_digest(projection,preview_label)
            assert live[0]["owner"]["expected_ui_digest"]==expected
            assert live[0]["child"]["fingerprint"]=="prototype_sha256_"+expected[7:]
        for field in ("project_ref","publication_ref","revision","webui_digest","semantic_digest"):
            assert proof[field]==projection[field]
        assert proof["is_current"] and live[0]["child"]["ready"] and live[0]["child"]["previewStatus"]=="ready"
        continuity=[row for row in receipt["checks"] if row["check"]=="actual_generated_source_local_state_modes_and_independent_observations"
            and row["width"]==width and row["revision"]==revision]
        assert len(continuity)==1 and continuity[0]["unsentDraft"] and continuity[0]["operationStatus"]=="running"
        screenshot=browser_case/f"native-{revision}-{width}-restored.png"
        with screenshot.open("rb") as handle:
            header=handle.read(24)
        assert header[:8]==b"\x89PNG\r\n\x1a\n" and struct.unpack(">II",header[16:24])==(width,height)
        captures.append({"breakpoint":breakpoint,"viewport":{"width":width,"height":height},
                         "status":"passed","evidence_ref":"screenshot:"+digest_file(screenshot)})
    receipt_ref="browser:"+digest_file(receipt_path)
    behavior=[{"id":name,"status":"passed","evidence_refs":[receipt_ref]} for name in
        ("render.ready","workspace.exact_inspection","workspace.mode_continuity","workspace.independent_observations")]
    report={"reviewer":{"kind":"agent","id":"agent:cw-fixture-browser","delegated_by":"user:cw-fixture-reviewer"},
        "behavior_checks":behavior,"visual_checks":captures,"expected_generation":before["generation"]}
    identity={"expected_change_id":before["change"]["change_id"],"expected_revision":revision,
              "expected_webui_digest":projection["webui_digest"]}
    failures={"before_observations":rejected(lambda:workflow.require_current_prototype_acceptance("scenario",case)),
        "incorrect_source":rejected(lambda:workflow.stage_prototype_review_evidence("scenario",case,**report,
            **{**identity,"expected_webui_digest":"sha256:"+"0"*64}))}
    evidence=workflow.stage_prototype_review_evidence("scenario",case,**report,**identity)
    assert workflow.stage_prototype_review_evidence("scenario",case,**report,**identity)==evidence
    assessment=ContextControlService(state_dir=workflow.state_dir).get_artifact(evidence["ref"])
    after_stage=workflow.describe("scenario",case)
    assert after_stage["generation"]==before["generation"] and not after_stage["prototype"]["stable"]
    assert after_stage["prototype"]["acceptance"] is None
    assert "decision" not in assessment and "accepted_at" not in assessment
    assert assessment["admitted_meaning"]["publication_ref"]==projection["publication_ref"]
    failures["staged_not_accepted"]=rejected(lambda:workflow.require_current_prototype_acceptance("scenario",case))
    # This is the separate explicit qualification verdict, never a verdict
    # generated by the model or inferred from a selected record or screenshot.
    decision={**report,"reviewer":{"kind":"human","id":"user:cw-fixture-reviewer"},
              "actor":"user:cw-fixture-reviewer"}
    failures["wrong_review"]=rejected(lambda:workflow.accept_prototype("scenario",case,**decision,
        review_evidence_ref="artifact://different-native-review"))
    accepted=workflow.accept_prototype("scenario",case,**decision,review_evidence_ref=evidence["ref"])
    acceptance=accepted["acceptance"]
    assert acceptance["revision"]==revision and acceptance["webui_digest"]==projection["webui_digest"]
    assert acceptance["admitted_meaning"]==assessment["admitted_meaning"]
    assert acceptance["admitted_meaning"]["semantic_digest"]==projection["semantic_digest"]
    assert workflow.require_current_prototype_acceptance("scenario",case)==acceptance
    assert accepted["workflow"]["change_set"]["gate"]=="automation"
    assert accepted["workflow"]["automation"]["status"]=="not_started"
    failures["stale_confirmation"]=rejected(lambda:workflow.accept_prototype("scenario",case,**decision,
        review_evidence_ref=evidence["ref"]))
    assert workflow.require_current_prototype_acceptance("scenario",case)==acceptance
    assert generation_publication_projection(workflow,publication_ref=projection["publication_ref"])==projection
    result={"schema":"adaos.e2e.composable_workspace_native_review.v1","status":"passed","synthetic_reviewer":True,
        "real_human_acceptance":False,"automation_started":False,"production_publication":False,
        "publication_ref":projection["publication_ref"],"browser_receipt":receipt_ref,
        "review_evidence":evidence,"assessment":assessment,"acceptance":acceptance,
        "rejected":failures,"generation_before":before["generation"],"generation_after":accepted["workflow"]["generation"],
        **({"installed_authoring":True,"frozen_source_scope":projection["source_scope"],
            "independent_presentation_digest":expected_installed_preview_digest(projection,preview_label)}
           if installed_runtime else {})}
    write(target/"receipt.json",result)
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authority-case",required=True,type=Path)
    parser.add_argument("--browser-case",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--installed-runtime-dir",type=Path,
                        help="Stopped managed installed-native stand from which to copy exact owner authority")
    parser.add_argument("--preview-label",help="Exact label retained in the actual owner materialization receipt")
    args=parser.parse_args()
    if bool(args.installed_runtime_dir)!=bool(args.preview_label):
        parser.error("Installed review requires both the retained runtime and actual label")
    result=qualify(args.authority_case.resolve(),args.browser_case.resolve(),args.output.resolve(),
        installed_runtime=args.installed_runtime_dir.resolve() if args.installed_runtime_dir else None,
        preview_label=args.preview_label)
    print(json.dumps({key:result[key] for key in ("status","publication_ref","synthetic_reviewer","generation_after")}))
