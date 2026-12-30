"""Connect the native PM rehearsal to its own sandbox skill after Prototype."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil

from adaos.services.ui_capabilities import validate_webui_capabilities
from adaos.services.ui_widget_inputs import flatten_widgets


SKILL = "product_manager_rehearsal"
SOURCE = Path(__file__).with_name(SKILL)


def connect_dialogue(webui: dict) -> dict:
    result = copy.deepcopy(webui)
    page = result["ui"]["application"]["desktop"]["pageSchema"]
    chat, = [widget for widget in flatten_widgets(page["widgets"]) if widget["id"] == "pm-dialogue"]
    if chat["type"] != "ui.chat" or chat["inputs"].get("draftOnly") is not True or chat.get("actions"):
        raise ValueError("The rehearsal requires the admitted PM draft dialogue")

    translations = json.loads((SOURCE / "locales.json").read_text(encoding="utf-8"))
    inputs = chat["inputs"]
    inputs.pop("draftOnly")
    inputs["placeholder"] = translations["en"]["briefPlaceholder"]
    inputs["placeholder_i18n"] = {"key": "rehearsal.briefPlaceholder",
                                  "translations": {locale: text["briefPlaceholder"] for locale, text in translations.items()}}
    inputs["conversation"]["owner"] = f"skill:{SKILL}"
    inputs["conversation"]["agent"].update(id=f"agent:{SKILL}:pm", label="Product Manager")
    tag = "pm.rehearsal.thread"
    chat["dataSource"] = {"kind": "skill", "name": f"{SKILL}.read_thread", "cacheTtlMs": 0,
                          "invalidationTags": [tag]}
    chat["actions"] = [{"on": "send", "type": "callSkill", "target": f"{SKILL}.submit_brief",
                        "params": {"text": "$event.text"}, "invalidates": [tag]}]
    validation = validate_webui_capabilities(result)
    if not validation["ok"]:
        raise ValueError(f"Invalid rehearsal dialogue realization: {validation['findings']}")
    return result


def install_sandbox_skill(ctx, manager) -> None:
    source = Path(ctx.paths.skills_workspace_dir()) / SKILL
    shutil.copytree(SOURCE, source)
    manager.prepare_runtime(SKILL, path=source)
    manager.activate_runtime(SKILL, allow_prepare=False)
