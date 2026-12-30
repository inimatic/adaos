from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.sdk.web import (
    diagnostic_catalog,
    modal_domain_contract,
    modal_domain_state,
    modal_interface,
    modal_ownership_contract,
    modal_route,
    navigate_modal_action,
    param_schema,
    skill_interface,
    skill_view,
    validate_webui,
)
from adaos.services.webui_contract import (
    validate_declarative_action_references,
    validate_form_action_bindings,
    validate_production_attachment_fields,
    validate_skill_tool_references,
    validate_webui_contract,
    validate_application_ui_contract,
    local_modal_opener_target,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_builder_file_mount_contract_projects_an_admitted_webui_action():
    from adaos.sdk.core.exporter import export
    from adaos.services.webui_interaction import webui_interaction_policy

    abi = json.loads((REPO_ROOT / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$defs": abi["$defs"], "$ref": "#/$defs/action"})
    exports = export(query="adaos.sdk.providers.file_mounts")["tools"]
    directory = next(row for row in exports if row["name"] == "adaos.sdk.providers.file_mounts.list_directory")
    runtime = directory["contract"]["runtime_support"]
    action = {
        "type": runtime["webui_action"], "target": runtime["webui_target"],
        "params": {
            "operation_id": runtime["operation_id"], "partition_id": "$state.mount.partition_id",
            "arguments": {"resource_ref": "$state.mount.resource_ref", "relative": "$event.relative"},
            "locationPreference": {"panel": "left", "restore": True},
        },
        "resultStateKey": "directory",
    }
    validator.validate(action)
    assert webui_interaction_policy()["actions"][action["type"]] == "request"
    assert not validator.is_valid({**action, "target": "adaos_drive_file_provider.list_directory"})
    assert not validator.is_valid({**action, "target": "capability:unrelated"})
    assert not validator.is_valid({**action, "params": {**action["params"], "target_node_id": "some-node"}})
    assert not validator.is_valid({**action, "params": {**action["params"], "intent": "mutation"}})
    assert not validator.is_valid({**action, "params": {**action["params"], "operation_id": "file.read"}})
    assert not validator.is_valid({**action, "params": {**action["params"], "locationPreference": {"panel": "../left"}}})


def test_builder_describes_the_browser_file_location_separately_from_the_provider():
    from adaos.services.skill_factory_worker import _exported_implementation_functions, _webui_capability_call_contract

    contract = _webui_capability_call_contract(_exported_implementation_functions())
    operation = contract["operations"]["capability:workspace.files.read"]["directory.list"]
    Draft202012Validator(contract["params_schema"]).validate(contract["example"]["params"])
    provider_page = {"items": [], "next_after": None}
    browser_page = {**provider_page, "relative": "Archive", "partition_id": "studio", "resource_ref": "partition:studio"}
    provider = Draft202012Validator(operation["output_schema"])
    browser = Draft202012Validator(operation["host_result_schema"])
    provider.validate(provider_page)
    browser.validate(browser_page)
    assert not provider.is_valid(browser_page)
    assert not browser.is_valid(provider_page)


def _local_modal_application(params):
    return {"interfaces": {"sample": {"views": {"sample.edit": {}}}},
        "desktop": {"pageSchema": {"widgets": [{"id": "open", "actions": [
            {"on": "click", "type": "navigateModal", "params": params}]}]}},
        "modals": {"editor": {"schema": {"widgets": [], "interface": {"routes": {
            "edit": {"view": "sample.edit", "params": {"id": {"required": True}}}}}}}}}


@pytest.mark.parametrize('params', [
    {"modalId": "editor"}, {"id": "editor"},
    {"modalId": "editor", "route": "edit", "params": {"id": "1"}},
    {"modalId": "editor", "view": "sample.edit", "params": {"id": "1"}},
    {"modalId": "editor", "address": {"route": "edit", "params": {"id": "1"}}},
])
def test_application_actions_can_open_and_address_a_declared_local_modal(params):
    assert validate_application_ui_contract(_local_modal_application(params)) == []


def test_system_file_source_picker_opens_without_an_application_modal():
    params = {"modalId": "adaos-file-sources", "resultBindings": {"file_source": "source"}}
    app = _local_modal_application(params)
    app.pop("modals")
    assert validate_application_ui_contract(app) == []
    assert local_modal_opener_target({"type": "navigateModal", "params": params}) is None
    params["address"] = {"route": "edit"}
    assert [issue.code for issue in validate_application_ui_contract(app)] == [
        "webui.action.navigate_system_picker_route",
    ]


def test_source_settings_hosts_only_a_declared_local_folder_modal():
    params = {"modalId": "adaos-file-source-settings", "localSourcesModalId": "editor"}
    app = _local_modal_application(params)
    assert not validate_application_ui_contract(app)
    params["localSourcesModalId"] = "nonexistent"
    assert [issue.code for issue in validate_application_ui_contract(app)] == [
        "webui.action.navigate_modal_unknown_target",
    ]


@pytest.mark.parametrize(('params', 'code'), [
    ({}, 'navigate_modal_outside_modal'),
    ({"modalId": "missing"}, 'navigate_modal_unknown_target'),
    ({"modalId": "editor", "route": "missing"}, 'navigate_modal_unknown_route'),
    ({"modalId": "editor", "view": "sample.missing"}, 'navigate_modal_unknown_route'),
    ({"modalId": "editor", "route": "edit"}, 'navigate_modal_missing_param'),
    ({"modalId": "editor", "route": "edit", "params": {"id": "1"},
      "address": {"route": "edit", "params": {}}}, 'navigate_modal_missing_param'),
])
def test_local_modal_admission_does_not_hide_invalid_owners_or_route_parameters(params, code):
    issues = validate_application_ui_contract(_local_modal_application(params))
    assert [issue.code for issue in issues] == ['webui.action.' + code]


def test_modal_action_explicit_target_uses_its_own_routes_not_the_current_modal():
    app = _local_modal_application({"modalId": "editor"})
    app['modals']['origin'] = {'schema': {'widgets': [{'actions': [
        {'type': 'navigateModal', 'params': {'modalId': 'editor', 'route': 'edit', 'params': {'id': '1'}}}
    ]}]}}
    assert not validate_application_ui_contract(app)
    app['modals']['editor']['schema']['interface']['routes'] = {}
    assert [row.code for row in validate_application_ui_contract(app)] == ['webui.action.navigate_modal_unknown_route']


@pytest.mark.parametrize('address', [{}, {'route': 'edit'}, {'address': {'view': 'sample.edit'}}])
def test_local_opener_proof_does_not_treat_addressed_state_changes_as_opening(address):
    action = {'type': 'navigateModal', 'params': {'modalId': 'editor', **address}}
    assert local_modal_opener_target(action) == (None if address else 'editor')


def test_named_form_commands_reject_orphan_submit_steps_in_nested_modals():
    form = {"type": "ui.form", "inputs": {"buttons": [{"id": "remove"}]}, "actions": [
        {"id": "remove", "on": "submit", "type": "callSkill", "target": "sample.remove"},
        {"id": "clear_selection", "on": "submit", "type": "updateState", "params": {"selected": ""}},
    ]}
    document = {"ui": {"registry": {"modals": {"editor": {"schema": {"widgets": [form]}}}}}}
    issues = validate_form_action_bindings(document)
    assert [issue.code for issue in issues] == ["webui.form.submit_action_unreachable"]
    assert "actions[1]" in issues[0].where
    assert any(issue.code == issues[0].code for issue in validate_webui_contract(document))
    form["actions"][1]["id"] = "remove"
    assert not validate_form_action_bindings(document)
    form["actions"].append({"on": "change:name", "type": "updateState", "params": {"dirty": True}})
    assert not validate_form_action_bindings(document)
    form["inputs"].pop("buttons")
    form["actions"][1]["id"] = "separate_legacy_submit_step"
    assert not validate_form_action_bindings(document)


def test_same_skill_tool_reference_validation_covers_actions_and_data_sources() -> None:
    issues = validate_skill_tool_references(
        {
            "widgets": [
                {
                    "id": "items",
                    "dataSource": {
                        "kind": "skill",
                        "name": "demo_skill.list_items",
                    },
                    "actions": [
                        {
                            "type": "callSkill",
                            "target": "demo_skill:refresh_items",
                        },
                        {
                            "type": "callSkill",
                            "target": "other_skill.refresh_items",
                        },
                    ],
                }
            ]
        },
        skill_id="demo_skill",
        declared_tools=[],
    )

    assert [issue.code for issue in issues] == [
        "webui.data_source.skill_tool_unknown",
        "webui.action.skill_tool_unknown"
    ]


def test_webui_actions_reject_nlu_only_context_references() -> None:
    action = {
        "on": "click:open",
        "type": "callHost",
        "target": "desktop.scenario.set",
        "params": {
            "scenario_id": "users_access",
            "webspace_id": "$ctx.webspace_id",
        },
    }
    webui = {
        "widgets": [
            {"id": "commands", "type": "input.commandBar", "actions": [action]}
        ]
    }

    issues = validate_declarative_action_references(webui)
    assert [issue.code for issue in issues] == ["webui.action.nlu_context_reference"]
    assert "webspace_id" in issues[0].where
    assert any(issue.code == issues[0].code for issue in validate_webui_contract(webui))

    action["params"]["webspace_id"] = "$client.webspaceId"
    assert validate_declarative_action_references(webui) == []


def test_typed_form_submit_uses_event_values_on_scenario_pages_and_modals():
    from adaos.services.ui_capabilities import validate_webui_capabilities

    action = {"on": "submit", "type": "callSkill", "target": "demo.update",
              "params": {"period": "$form.period", "constraints": "$form.constraints"}}
    form = {"id": "range", "type": "ui.form", "actions": [action]}
    document = {"ui": {"application": {"modals": {"calendar": {
        "schema": {"id": "calendar", "widgets": [form]}}}}}}
    issues = validate_declarative_action_references(document)
    assert len(issues) == 2 and all(issue.code == "webui.action.form_context_reference" for issue in issues)
    assert all("$event.values" in issue.message for issue in issues)
    assert all("modals.calendar" in issue.where for issue in issues)
    findings = validate_webui_capabilities(document)["findings"]
    assert len([f for f in findings if f["code"] == "webui.action.form_context_reference"]) == 2
    action["params"] = {"period": "$event.values.period", "constraints": "$event.values.constraints"}
    assert not validate_declarative_action_references(document)
    assert not any(f["code"] == "webui.action.form_context_reference" for f in
                   validate_webui_capabilities(document)["findings"])


def test_sdk_helpers_build_valid_addressed_modal_contract() -> None:
    webui = {
        "skill": "demo_skill",
        "interface": skill_interface(
            "demo.notes.list",
            {
                "demo.notes.list": skill_view("Notes", surfaces=["modal"]),
                "demo.note.edit": skill_view(
                    "Edit note",
                    surfaces=["modal"],
                    params={"note_id": param_schema(required=True)},
                ),
            },
        ),
        "registry": {
            "modals": {
                "demo_modal": {
                    "implements": ["demo.notes.list", "demo.note.edit"],
                    "schema": {
                        "id": "demo_modal",
                        "interface": modal_interface(
                            "notes.list",
                            {
                                "notes.list": modal_route(
                                    "demo.notes.list",
                                    state={"mode": "list"},
                                ),
                                "note.edit": modal_route(
                                    "demo.note.edit",
                                    params={"note_id": param_schema(required=True)},
                                    state={"mode": "edit", "selectedId": "$params.note_id"},
                                ),
                            },
                            domain=modal_domain_contract(
                                "notes.list",
                                {
                                    "notes.list": modal_domain_state(
                                        "notes.list",
                                        view="demo.notes.list",
                                        kind="collection",
                                    ),
                                    "note.edit": modal_domain_state(
                                        "note.edit",
                                        view="demo.note.edit",
                                        kind="entity",
                                        entity_type="note",
                                        entity_id_param="note_id",
                                        entity_id_state_key="selectedId",
                                    ),
                                },
                            ),
                            ownership=modal_ownership_contract(
                                "demo_skill",
                                domain_store="skill_memory",
                                projection="webio:demo_skill.notes",
                                route_keys=["mode", "selectedId"],
                                persistence_ack="tool:demo_skill.save_note",
                                durability="skill_local_memory",
                            ),
                        ),
                        "widgets": [
                            {
                                "id": "notes",
                                "type": "ui.list",
                                "actions": [
                                    navigate_modal_action(
                                        "note.edit",
                                        params={"note_id": "$event.id"},
                                    )
                                ],
                            }
                        ],
                    },
                }
            }
        },
    }

    assert validate_webui(webui, skill_id="demo_skill") == []
    assert validate_webui_contract(webui, skill_id="demo_skill") == []


def test_webui_diagnostic_catalog_exposes_modal_domain_codes() -> None:
    catalog = diagnostic_catalog()

    assert catalog["webui.modal.domain.state_route_unknown"]["severity"] == "error"
    assert catalog["webui.modal.ownership_owner_missing"]["owner"] == "skill"


def test_webui_typescript_contract_artifact_covers_modal_domain_and_diagnostics() -> None:
    text = (REPO_ROOT / "src" / "adaos" / "abi" / "webui.v1.types.d.ts").read_text(encoding="utf-8")

    assert "type WebUiFormFieldType" in text
    assert "interface WebUiFormField" in text
    assert "interface WebUiFormInputs" in text
    assert "interface WebUiFormWidgetConfig" in text
    assert "interface WebUiModalDomainContract" in text
    assert "interface WebUiOwnershipContract" in text
    assert "interface WebUiModalHistoryContract" in text
    assert "interface WebUiContractDiagnosticsPayload" in text


def test_validator_rejects_broken_modal_domain_contract() -> None:
    issues = validate_webui(
        {
            "skill": "demo_skill",
            "interface": skill_interface(
                "demo.notes.list",
                {
                    "demo.notes.list": skill_view(surfaces=["modal"]),
                },
            ),
            "registry": {
                "modals": {
                    "demo_modal": {
                        "implements": ["demo.notes.list"],
                        "schema": {
                            "id": "demo_modal",
                            "interface": modal_interface(
                                "notes.list",
                                {
                                    "notes.list": modal_route("demo.notes.list"),
                                },
                                domain=modal_domain_contract(
                                    "missing.state",
                                    {
                                        "notes.list": modal_domain_state(
                                            "missing.route",
                                            view="demo.notes.list",
                                            kind="collection",
                                        )
                                    },
                                ),
                            ),
                            "widgets": [],
                        },
                    }
                }
            },
        },
        skill_id="demo_skill",
    )

    codes = {issue["code"] for issue in issues}
    assert "webui.modal.domain.default_state_unknown" in codes
    assert "webui.modal.domain.state_route_unknown" in codes
    assert "webui.modal.domain.ownership_missing" in codes


def test_production_attachment_field_requires_exact_browser_contract() -> None:
    field = {
        "id": "photo",
        "type": "fileUpload",
        "fileStorage": "skill",
        "uploadTarget": "roster.upload_attachment",
        "readTarget": "roster.read_attachment",
        "maxBytes": 5 * 1024 * 1024,
    }
    webui = {"widgets": [{"id": "editor", "type": "ui.form", "inputs": {"fields": [field]}}]}

    assert validate_production_attachment_fields(webui) == []
    assert validate_webui_contract(webui) == []

    field["readTarget"] = "other.read_attachment"
    issues = validate_production_attachment_fields(webui)
    assert [issue.code for issue in issues] == [
        "webui.form.production_attachment_config_invalid"
    ]
    field["readTarget"] = "roster.upload_attachment"
    assert validate_production_attachment_fields(webui)[0].code == (
        "webui.form.production_attachment_config_invalid"
    )
    field["readTarget"] = "roster.read_attachment"
    field["maxBytes"] = 32 * 1024 * 1024
    assert validate_production_attachment_fields(webui) == []
    field["maxBytes"] = 64 * 1024 * 1024 + 1
    assert validate_production_attachment_fields(webui)[0].code == (
        "webui.form.production_attachment_config_invalid"
    )


def test_production_attachment_tools_must_be_declared_by_owned_skill() -> None:
    webui = {
        "widgets": [
            {
                "id": "editor",
                "type": "ui.form",
                "inputs": {
                    "fields": [
                        {
                            "id": "photo",
                            "type": "fileUpload",
                            "fileStorage": "skill",
                            "uploadTarget": "roster.upload_attachment",
                            "readTarget": "roster.read_attachment",
                            "maxBytes": 1024,
                        }
                    ]
                },
            }
        ]
    }

    issues = validate_skill_tool_references(
        webui,
        skill_id="roster",
        declared_tools=["upload_attachment"],
    )

    assert [issue.code for issue in issues] == [
        "webui.form.production_attachment_tool_unknown"
    ]
    assert "roster.read_attachment" in issues[0].message


def test_production_attachment_contract_supports_standalone_file_upload_widget() -> None:
    webui = {
        "widgets": [
            {
                "id": "note-file",
                "type": "input.fileUpload",
                "inputs": {
                    "fileStorage": "skill",
                    "uploadTarget": "notebook.upload_attachment",
                    "readTarget": "notebook.read_attachment",
                    "maxBytes": 10485760,
                },
            }
        ]
    }

    assert validate_production_attachment_fields(webui) == []
    assert validate_skill_tool_references(
        webui,
        skill_id="notebook",
        declared_tools={"upload_attachment", "read_attachment"},
    ) == []
