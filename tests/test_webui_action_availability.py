from jsonschema import Draft202012Validator

from adaos.services.builder.semantic_ui import _schema
from adaos.services.builder.traceability import digest
from adaos.services.builder.ui_patch_validation import describe_patch_target, patch_contract, preview_patch
from adaos.services.webui_interaction import webui_action_availability_policy, webui_interaction_identity


def test_action_availability_is_additive_for_existing_webui():
    abi = _schema("webui.v1.schema.json")
    validate = Draft202012Validator({"$ref": "#/$defs/action", "$defs": abi["$defs"]}).is_valid
    legacy = {"on": "click:scan", "type": "callHost", "target": "media_indexer.action"}
    assert validate(legacy)
    assert validate({**legacy, "availability": {"requireFresh": "state_sync"}})
    assert not validate({**legacy, "availability": {"requires": "online"}})
    assert not validate({**legacy, "availability": {"recovery": "repeat"}})

    policy = webui_action_availability_policy()
    assert policy["routes"]["callHost"] == "accept_commands"
    assert policy["recovery"]["defaults"]["live_reads"] == "wait"
    assert patch_contract()["action_availability"]["policy"] == policy
    assert webui_interaction_identity()["source_digest"] == (
        "sha256:1d21a7e267224e444a6fc02bf299b053720773b3c84bb92814712962781405d0"
    )


def test_builder_inspects_and_previews_exact_action_availability():
    widget = {
        "id": "controls",
        "type": "ui.actions",
        "area": "main",
        "inputs": {"buttons": [{"id": "scan", "label": "Scan"}]},
        "actions": [{"id": "scan", "on": "click:scan", "type": "callHost", "target": "media_indexer.action"}],
    }
    page = {
        "id": "page",
        "layout": {
            "version": 2, "pattern": "document", "density": "comfortable", "contentWidth": "fluid", "scroll": "page",
            "regions": [{"id": "main", "role": "main", "presentation": {"wide": "pane", "compact": "stack"}}],
        },
        "widgets": [widget],
    }
    document = {"ui": {"application": {"desktop": {"pageSchema": page}}}}
    action_ref = "action:controls:scan"
    source_digest = digest(document)
    inspected = describe_patch_target(document, action_ref, ["availability"], expected_digest=source_digest)
    assert inspected["ok"], inspected
    assert inspected["property_schema"]["properties"]["recovery"]["enum"] == ["reject", "wait"]

    operation = {"operation": "set", "target_ref": action_ref, "property_path": ["availability"],
                 "value": {"requireFresh": "state_sync", "recovery": "reject"}}
    preview = preview_patch(document, [operation], expected_digest=source_digest, write_refs=[action_ref])
    assert preview["ok"], preview["findings"]
    action = preview["document"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["actions"][0]
    assert action["availability"] == operation["value"]
    assert "availability" not in widget["actions"][0]
