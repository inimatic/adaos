"""Serve exact registry Builder source to an isolated Client browser test.

The artifact and locale resources are read from the supplied development
checkout, not from installed runtime state. The owner transport is explicitly
a fixture; stage identities/statuses use the ordinary Core owner projector.
No user data or credential is obtained and no owner command is executed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any


def build(registry_root: Path) -> dict[str, Any]:
    from adaos.services.builder.process_stages import process_stages

    root = (registry_root / "scenarios/builder").resolve()
    raw = (root / "webui.json").read_bytes()
    webui = json.loads(raw)
    from importlib.resources import files
    from jsonschema import Draft202012Validator
    from adaos.services.ui_capabilities import validate_webui_capabilities
    from adaos.services.webui_contract import validate_webui_contract
    Draft202012Validator(json.loads(files("adaos.abi").joinpath("webui.v1.schema.json").read_text(encoding="utf-8"))).validate(webui)
    admission = validate_webui_capabilities(webui)
    if not admission["ok"] or validate_webui_contract(webui):
        raise ValueError("Actual Builder source failed the ordinary WebUI capability/contract gate")
    application = webui["ui"]["application"]
    dictionaries: dict[str, dict[str, str]] = {"en": {}, "ru": {}}
    for resource in application.get("resources", {}).values():
        if resource.get("role") != "i18n":
            continue
        locale = resource.get("locale")
        if locale not in dictionaries:
            continue
        path = (root / resource["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Builder i18n resource is not an owned package file")
        dictionaries[locale].update(json.loads(path.read_text(encoding="utf-8-sig")))
    workflow = {
        "object_id": "cw-adoption-project", "active_phase": "prototype",
        "workflow_description": {"state": "prototype_review"},
        "prototype": {"head_revision": "002", "stable": True, "status": "working"},
        "change": {"change_id": "cw-adoption-change", "status": "active"},
        "automation": {}, "delivery": {}, "publication": {},
    }
    rows = process_stages(workflow)
    # The stage projector is the real Core implementation. The rest of these
    # are deliberately retained read-response specimens; they certify UI
    # continuity, not a real selected application or lifecycle transition.
    for row in rows:
        row["title_i18n"] = {"key": "builder.stage." + row["stage"], "fallback": row["title"]}
        row["subtitle_i18n"] = {"key": "builder.stage." + (
            "gate." + row["stage"] if row["disabled"] else "status." + row["status"]), "fallback": row["subtitle"]}
    workbench = {
        "view": {"request": "Fixture: conference translation workspace", "change_id": "cw-adoption-change",
                 "source_message_count": 1, "clarification": {"pending": False}},
        "current": {"phase": "Prototype", "summary": "Review the working prototype (fixture)"},
        "commands": {"accept_prototype": True}, "title": "Conference translation (fixture)",
        "workflow_generation": 7, "description": "Isolated UI adoption witness", "object_type": "scenario",
        "archived": False, "phase": "prototype", "can_edit_prototype": True, "can_edit_automation": False,
        "can_return_to_prototype": False, "can_prepare_candidate": False, "can_decide_candidate": False,
        "can_checkpoint": False, "can_publish": False, "can_start_implementation": False,
        "availability_state": "available", "conversation_id": "conv.fixture.builder.adoption",
        "topic_id": "topic.fixture.builder.adoption", "thread_id": "topic.fixture.builder.adoption",
        "data_profile": {"profile_id": "fixture", "generation": 0, "status": "available", "label": "Fixture only"},
    }
    reads = {
        "y:data/dialog": {},
        "skill:builder_sdk_control_skill.get_workbench": workbench,
        "skill:builder_sdk_control_skill.get_project": {
            "viewing_label": "historical preview r1", "working_label": "working prototype r2",
            "preview_inspection": {"schema": "adaos.ui.workspace_preview.v1", "status": "not_selected", "source_webspace_id": "cw-adoption-isolated"},
        },
        "skill:builder_sdk_control_skill.get_runtime_revisions": {
            "summary": "Builder own runtime (fixture)", "status": "available",
            "selection": {"runtime_root_ref": "fixture:builder-runtime", "release_digest": "fixture"},
            "lifecycle": {"runtime": {"admission": "available", "expires_at": None}},
        },
        "skill:builder_sdk_control_skill.get_process_stages": rows,
        "skill:builder_sdk_control_skill.get_llm_options": {
            "value": "fixture-model", "options": [{"id": "fixture-model", "label": "Fixture model", "value": "fixture-model"}],
        },
        "skill:builder_sdk_control_skill.get_review": {"items": []},
        "skill:builder_sdk_control_skill.get_data_profiles": [],
        "stream:voice_chat.messages": {"messages": [
            {"id": "fixture-user", "from": "user", "text": "Can we show a translation workspace?", "ts": 1760000000000},
            {"id": "fixture-builder", "from": "hub", "text": "Review the prototype first. No service has been deployed.", "ts": 1760000001000},
        ]},
        "mcp:applications.lifecycle.source": {
            "application_id": "fixture:translation", "summary": "Private Beta v0.1.0 (fixture)",
            "runtime": {"admission": "selected", "expires_at": None, "admission_kind": "trial"},
            "candidate": {"status": "pending"}, "materialization": {"status": "ready"},
        },
    }
    return {"schema": "adaos.e2e.builder_workbench_adoption.v1", "scope": "fixture owner responses, exact registry WebUI and i18n; Core stage projection",
            "source_sha256": hashlib.sha256(raw).hexdigest(), "webui": webui, "dictionaries": dictionaries, "reads": reads}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    result = build(arguments.registry_root)
    arguments.output.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(json.dumps({"source_sha256": result["source_sha256"], "scope": result["scope"]}))


if __name__ == "__main__":
    main()
