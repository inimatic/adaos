from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError


def _load_schema() -> dict:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "adaos"
        / "abi"
        / "webui.v1.schema.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def test_large_form_attachments_require_qualified_skill_storage():
    schema = _load_schema()
    fields = Draft202012Validator({"$ref": "#/$defs/formField", "$defs": schema["$defs"]})
    upload = {"id": "audio", "type": "fileUpload", "maxBytes": 3_000_000_000}
    binding = {"uploadTarget": "meeting.upload", "readTarget": "meeting.read"}
    assert fields.is_valid({**upload, **binding, "fileStorage": "skill"})
    assert not fields.is_valid({**upload, **binding, "fileStorage": "prototype"})
    assert not fields.is_valid({**upload, "fileStorage": "skill", "uploadTarget": "meeting.upload"})
    assert not fields.is_valid(upload)
    assert not fields.is_valid({**upload, **binding, "fileStorage": "skill", "maxBytes": 3_000_000_001})


def test_file_upload_accepts_an_optional_boolean_multiple_selection():
    schema = _load_schema()
    for kind in ("widgetConfig", "widgetCatalogEntry"):
        widget = Draft202012Validator({"$ref": f"#/$defs/{kind}", "$defs": schema["$defs"]})
        value = {"id": "drive-upload", "type": "input.fileUpload", "area": "main"}
        assert widget.is_valid(value)
        assert widget.is_valid({**value, "inputs": {"multiple": True, "skill": "drive"}})
        assert not widget.is_valid({**value, "inputs": {"multiple": "true"}})


def _layout(
    *regions: tuple[str, str],
    pattern: str = "document",
    variants: list[dict] | None = None,
) -> dict:
    declared = regions or (("main", "main"),)
    value = {
        "version": 2,
        "pattern": pattern,
        "density": "comfortable",
        "contentWidth": "fluid",
        "scroll": "page",
        "regions": [
            {
                "id": region_id,
                "role": role,
                "presentation": {"wide": "pane", "compact": "stack"},
            }
            for region_id, role in declared
        ],
    }
    if variants is not None:
        value["variants"] = variants
    return value


def _layout_variant(
    variant_id: str,
    *regions: tuple[str, str],
    pattern: str = "document",
    when: str | None = None,
    default: bool = False,
) -> dict:
    value = _layout(*regions, pattern=pattern)
    value.pop("version")
    value["id"] = variant_id
    if when is not None:
        value["when"] = when
    if default:
        value["default"] = True
    return value


def test_decision_labels_and_conditional_primary_are_presentation_only_admitted_properties():
    schema=_load_schema()
    validator=Draft202012Validator({"$ref":"#/$defs/actionsInputs","$defs":schema["$defs"]})
    value={"variant":"autoOverflow","labelPolicy":"complete","buttons":[{"id":"review","kind":"primary",
        "primaryWhen":"$state.current === 'review'","overflow":"never","label":"Review the exact edition"}]}
    assert validator.is_valid(value)
    assert not validator.is_valid({**value,"variant":"tabs"})
    assert not validator.is_valid({**value,"compactIconOnly":True})
    assert not validator.is_valid({**value,"buttons":[{**value['buttons'][0],"kind":"danger"}]})
    assert not validator.is_valid({**value,"buttons":[{**value['buttons'][0],"primaryWhen":""}]})
    assert validator.is_valid({"variant":"autoOverflow","buttons":[{"id":"review","kind":"primary"}]})


@pytest.mark.parametrize("definition", ["widgetConfig", "widgetCatalogEntry"])
@pytest.mark.parametrize(
    "media,valid",
    [
        ("/assets/icon.png", True),
        ({"path": "/media/files/content/icon.png"}, True),
        (None, True),
        (True, False),
        (42, False),
        ([], False),
    ],
)
def test_collection_grid_icon_media_overrides(definition, media, valid):
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": f"#/$defs/{definition}", "$defs": schema["$defs"]}
    )
    assert (
        validator.is_valid(
            {
                "id": "tiles",
                "type": "collection.grid",
                "area": "main",
                "inputs": {"iconMediaOverrides": {"item": media}},
            }
        )
        is valid
    )


@pytest.mark.parametrize(
    "value,valid",
    [
        (True, True),
        (False, True),
        ("$state.archived", True),
        ("$state.filters.archived", True),
        ("false", False),
        (1, False),
        ({}, False),
    ],
)
def test_standalone_toggle_preserves_supported_state_binding(value, valid):
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/toggleInputs", "$defs": schema["$defs"]}
    )
    assert validator.is_valid({"value": value}) is valid


@pytest.mark.parametrize("value,valid", [(True, True), (False, False), ("yes", False), (1, False)])
def test_details_status_strip_is_explicit_presentation(value, valid):
    schema = _load_schema()
    validator = Draft202012Validator({"$ref": "#/$defs/detailsInputs", "$defs": schema["$defs"]})
    assert validator.is_valid({"statusStrip": value, "stateBindings": {"phase": "phase"}}) is valid
    assert validator.is_valid({"presentation": "header"})  # Existing raw details remain valid.


def test_action_button_supports_client_localized_tooltip():
    schema = _load_schema()
    Draft202012Validator(
        {"$ref": "#/$defs/actionButton", "$defs": schema["$defs"]}
    ).validate(
        {
            "id": "create",
            "title": "New application",
            "title_i18n": {"key": "application.create"},
        }
    )


@pytest.mark.parametrize("remember_viewport", [True, False])
def test_site_preview_accepts_local_viewport_persistence(remember_viewport):
    schema = _load_schema()
    Draft202012Validator(
        {"$ref": "#/$defs/sitePreviewInputs", "$defs": schema["$defs"]}
    ).validate(
        {
            "siteId": "adaos",
            "route": "/",
            "minHeight": 480,
            "rememberViewport": remember_viewport,
        }
    )


def test_site_preview_accepts_only_exact_declarative_site_identity():
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/sitePreviewInputs", "$defs": schema["$defs"]}
    )
    base = {"route": "/", "minHeight": 480}
    validator.validate({**base, "siteId": "$state.site_project_site_id"})
    assert not validator.is_valid({**base, "siteId": "$event.site_id"})
    assert not validator.is_valid({**base, "siteId": "https://example.test"})
    assert not validator.is_valid({**base, "siteId": "$state.site-id"})


def test_site_preview_accepts_governed_source_inspection_bindings():
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/sitePreviewInputs", "$defs": schema["$defs"]}
    )
    validator.validate(
        {
            "siteId": "$state.site_project_site_id",
            "route": "/",
            "minHeight": 480,
            "interactionMode": "$state.canvas_interaction_mode",
            "selectedSourceAnchor": "$state.selected_source_anchor",
            "selectedSourceAnchorStateKey": "selected_source_anchor",
            "selectedSectionStateKey": "selected_sections_id",
            "inspectorModeStateKey": "inspector_mode",
        }
    )
    assert not validator.is_valid(
        {
            "siteId": "adaos",
            "route": "/",
            "minHeight": 480,
            "interactionMode": "$event.mode",
        }
    )
    assert not validator.is_valid(
        {
            "siteId": "adaos",
            "route": "/",
            "minHeight": 480,
            "selectedSectionStateKey": "state.section",
        }
    )


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "resourceQuery", "resourceType": "prototype.subjects"},
        {"kind": "skill", "name": "subjects_skill.list_subjects"},
        {
            "kind": "mcp",
            "toolId": "applications.access.users",
            "arguments": {},
            "dryRun": True,
            "resultPath": "response.result.users_access.subjects",
        },
    ],
)
def test_form_options_accept_authoritative_read_sources(source):
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/formField", "$defs": schema["$defs"]}
    )
    validator.validate(
        {
            "id": "subject_ref",
            "type": "dropdown",
            "optionsDataSource": source,
            "optionValuePath": "id",
            "optionLabelPaths": ["name"],
        }
    )


@pytest.mark.parametrize(
    "patch,valid",
    [
        ({}, True),
        ({"rememberSelection": "yes"}, False),
        ({"selectedStateKey": "draft.mode"}, False),
        ({"selectedStateKey": "__proto__"}, False),
        ({"options": []}, False),
        ({"optionsDataSource": {"kind": "static", "value": []}}, False),
    ],
)
def test_remembered_menu_selection_contract(patch, valid):
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/actionButton", "$defs": schema["$defs"]}
    )
    button = {
        "id": "view",
        "rememberSelection": True,
        "selectedStateKey": "view",
        "options": [{"id": "basic"}, {"id": "detailed"}],
        **patch,
    }
    assert validator.is_valid(button) is valid


def test_actions_inputs_accept_dynamic_tabs_with_a_fixed_command() -> None:
    schema = _load_schema()
    validator = Draft202012Validator(
        {"$ref": "#/$defs/actionsInputs", "$defs": schema["$defs"]}
    )

    validator.validate(
        {
            "variant": "tabsWithMore",
            "selectedStateKey": "selectedSystemNodeId",
            "itemsPath": "members",
            "itemIdPath": "node_id",
            "itemLabelPath": "display_name",
            "itemActivityPath": "status",
            "fixedButtons": {"id": "add", "label": "Add"},
            "fixedPlacement": "end",
            "maxItems": 100,
        }
    )


def test_i18n_text_spec_accepts_bounded_inline_translations() -> None:
    schema = _load_schema()["$defs"]["i18nTextSpec"]

    Draft202012Validator(schema).validate(
        {
            "key": "scenario.applications.actions.auto_update",
            "fallback": "Auto update",
            "translations": {"en": "Auto update", "ru": "Автообновление"},
        }
    )
    Draft202012Validator(schema).validate(
        {"translations": {"en": "Applications", "ru": "Приложения"}}
    )


@pytest.mark.parametrize(
    "spec",
    (
        {},
        {"fallback": "Applications"},
        {"translations": {}},
        {"translations": {"en": ""}},
    ),
)
def test_i18n_text_spec_rejects_unresolvable_inline_translations(spec: dict) -> None:
    schema = _load_schema()["$defs"]["i18nTextSpec"]

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(spec)


def test_webui_schema_accepts_grouped_filterable_image_cards() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "catalog",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "cards",
                                "type": "ui.list",
                                "area": "main",
                                "inputs": {
                                    "variant": "cards",
                                    "titleKey": "title",
                                    "accentKey": "release_cycle.accent",
                                    "imageKey": "media.src",
                                    "initialsKey": "owner.initials",
                                    "imageAltKey": "media.alt",
                                    "groupBy": "category",
                                    "groupDisplay": "accordion",
                                    "cardMinWidth": 220,
                                    "cardImageRatio": "4 / 3",
                                    "meta": [
                                        {
                                            "key": "attention.icon",
                                            "kind": "icon",
                                            "titleKey": "attention.message",
                                            "colorKey": "attention.color",
                                        },
                                        {
                                            "key": "duration",
                                            "label": "Time",
                                            "kind": "badge",
                                        },
                                        {
                                            "key": "favorite",
                                            "kind": "boolean",
                                            "trueLabel": "Favorite",
                                        },
                                    ],
                                    "filters": [
                                        {
                                            "key": "category",
                                            "stateKey": "categoryFilter",
                                            "operator": "equals",
                                        },
                                        {
                                            "key": "duration",
                                            "stateKey": "maxDuration",
                                            "operator": "lte",
                                        },
                                    ],
                                    "buttons": [
                                        {
                                            "id": "favorite",
                                            "label": "Favorite",
                                            "icon": "heart-outline",
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_package_owned_lazy_accordion_reads() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "system-progressive",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "progressive-details",
                                "type": "disclosure.accordion",
                                "area": "main",
                                "inputs": {
                                    "items": [
                                        {"id": "activity", "title": "Recent activity"},
                                        {"id": "technical", "title": "Technical details"},
                                    ],
                                    "lazyDataSources": {
                                        "activity": {
                                            "source": {
                                                "kind": "skill",
                                                "name": "management_skill.get_system_details",
                                                "params": {"section": "activity"},
                                                "preserveLastValue": True,
                                                "maxRequestHz": 0.2,
                                            },
                                            "resultPath": "item",
                                            "loadingText": "Loading activity...",
                                            "unavailableText": "Activity is unavailable.",
                                        }
                                    },
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_safe_state_mutations_and_membership_filter() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "interactive-catalog",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "catalog",
                                "type": "ui.list",
                                "area": "main",
                                "inputs": {
                                    "filters": [
                                        {
                                            "key": "id",
                                            "stateKey": "favorites",
                                            "operator": "in",
                                        }
                                    ],
                                },
                                "actions": [
                                    {
                                        "on": "click:favorite",
                                        "type": "mutateState",
                                        "params": {
                                            "operations": [
                                                {
                                                    "op": "toggleArrayItem",
                                                    "path": "favorites",
                                                    "value": "$event.id",
                                                },
                                                {
                                                    "op": "increment",
                                                    "path": "cart.$event.id",
                                                    "amount": 1,
                                                    "min": 0,
                                                },
                                            ]
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_app_shell_playback_endpoint_provider() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "media",
                        "layout": _layout(),
                        "widgets": [],
                        "playbackEndpoint": {
                            "schema": "adaos.playback.endpoint_provider.v1",
                            "adapter": {
                                "skill": "media_control_skill",
                                "inbox_method": "endpoint_inbox",
                                "open_session_method": "open_endpoint_session",
                                "pull_commands_method": "pull_commands",
                                "reconcile_method": "reconcile_endpoint",
                            },
                            "heartbeat_interval_ms": 15000,
                            "command_poll_interval_ms": 3000,
                            "queue_window_limit": 30,
                        },
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_singleton_widget_actions_and_tags() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "builder-files",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "file-toolbar",
                                "type": "ui.actions",
                                "area": "main",
                                "inputs": {
                                    "buttons": {
                                        "id": "choose-file",
                                        "label": "Choose file",
                                    }
                                },
                                "actions": {
                                    "on": "click:choose-file",
                                    "type": "openModal",
                                    "params": {"modalId": "file-picker"},
                                },
                            },
                            {
                                "id": "artifact-workbench",
                                "type": "item.textEditor",
                                "area": "main",
                                "dataSource": {
                                    "kind": "skill",
                                    "name": "builder_sdk_control_skill.read_project_file",
                                    "invalidationTags": "builder.project.files",
                                },
                                "actions": {
                                    "on": "save",
                                    "type": "callSkill",
                                    "target": "builder_sdk_control_skill.save_project_file",
                                    "invalidates": "builder.project.files",
                                },
                            },
                            {
                                "id": "preview-actions",
                                "type": "ui.actions",
                                "area": "main",
                                "inputs": {
                                    "buttons": {
                                        "id": "open-dev-link",
                                        "label": "Open preview",
                                    }
                                },
                                "actions": {
                                    "on": "click:open-dev-link",
                                    "type": "callSkill",
                                    "target": "builder_sdk_control_skill.get_preview",
                                    "params": {
                                        "_meta": {"current_scenario": "builder"}
                                    },
                                    "openResultUrl": True,
                                    "resultUrlPath": "preview_url",
                                    "resultPreferCurrentOrigin": True,
                                },
                            },
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_command_overflow_priority() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "commands",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "toolbar",
                                "type": "ui.actions",
                                "area": "main",
                                "inputs": {
                                    "variant": "autoOverflow",
                                    "buttons": [
                                        {
                                            "id": "save",
                                            "label": "Save",
                                            "kind": "primary",
                                            "priority": 100,
                                            "overflow": "never",
                                        }
                                    ],
                                },
                                "actions": [
                                    {
                                        "on": "click:save",
                                        "type": "updateState",
                                        "params": {"saved": True},
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_requires_call_mcp_target() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "applications",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "commands",
                                "type": "ui.actions",
                                "area": "main",
                                "inputs": {
                                    "buttons": [{"id": "plan", "label": "Plan"}]
                                },
                                "actions": {
                                    "on": "click:plan",
                                    "type": "callMcp",
                                    "toolId": "applications.plan",
                                    "arguments": {"application_id": "applications"},
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)

    action = payload["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0][
        "actions"
    ]
    action["target"] = action.pop("toolId")
    action["params"] = action.pop("arguments")
    Draft202012Validator(schema).validate(payload)


def test_webui_schema_requires_interval_for_auto_actions() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "bad-auto-action",
                        "layout": _layout(),
                        "widgets": [
                            {"id": "content", "type": "item.details", "area": "main"}
                        ],
                        "autoActions": [
                            {
                                "id": "tick",
                                "action": {
                                    "type": "updateState",
                                    "params": {"tick": True},
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_responsive_form_layout() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "responsive-form",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "filters",
                                "type": "ui.form",
                                "area": "main",
                                "inputs": {
                                    "layout": "responsiveGrid",
                                    "minFieldWidth": 180,
                                    "fields": [
                                        {
                                            "id": "search",
                                            "type": "shortText",
                                            "label": "Search",
                                        },
                                        {
                                            "id": "notes",
                                            "type": "longText",
                                            "label": "Notes",
                                            "span": "full",
                                        },
                                    ],
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_provider_projected_dynamic_form_fields() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "release-settings",
                "type": "ui.form",
                "dataSource": {
                    "kind": "mcp",
                    "toolId": "applications.setup.show",
                    "arguments": {"application_id": "$state.selectedApplicationId"},
                    "dryRun": True,
                },
                "inputs": {
                    "selectedStateKey": "selectedSetupComponentRef",
                    "recordsPath": "setup.editors.settings",
                    "fieldsPath": "fields",
                    "valuesPath": "values",
                    "fields": [],
                },
            }
        ]
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_localized_layout_region_label() -> None:
    schema = _load_schema()
    layout = _layout(("main", "collection"), ("details", "detail"))
    layout["regions"][1]["label"] = "Details"
    layout["regions"][1]["label_i18n"] = {"key": "layout.details"}
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "localized-region",
                        "layout": layout,
                        "widgets": [],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_deterministic_tabs_modal_page_and_multistep_behaviors() -> (
    None
):
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "behaviors": [
            {
                "id": "recipe-editor",
                "kind": "multistep",
                "statePath": "recipeEditor.step",
                "initial": "details",
                "states": [
                    {
                        "id": "details",
                        "label_i18n": {"key": "recipes.step.details"},
                        "view": "recipe-details",
                    },
                    {
                        "id": "ingredients",
                        "label": "Ingredients",
                        "view": "recipe-ingredients",
                    },
                    {
                        "id": "review",
                        "label": "Review",
                        "view": "recipe-review",
                        "terminal": True,
                    },
                ],
                "transitions": [
                    {
                        "on": "next",
                        "from": "details",
                        "to": "ingredients",
                        "effect": "local_state",
                    },
                    {
                        "on": "next",
                        "from": "ingredients",
                        "to": "review",
                        "guard": "recipe.valid",
                        "effect": "local_state",
                    },
                    {
                        "on": "submit",
                        "from": "review",
                        "to": "review",
                        "effect": "runtime_action",
                        "action": {"type": "callHost", "target": "recipes.save"},
                    },
                ],
            },
            {
                "id": "recipe-tabs",
                "kind": "tabs",
                "initial": "all",
                "states": [{"id": "all"}, {"id": "favorites"}],
                "transitions": [
                    {
                        "on": "favorite",
                        "from": "all",
                        "to": "favorites",
                        "effect": "none",
                    }
                ],
            },
            {
                "id": "recipe-modal",
                "kind": "modal",
                "initial": "closed",
                "states": [{"id": "closed"}, {"id": "open"}],
                "transitions": [
                    {
                        "on": "open",
                        "from": "closed",
                        "to": "open",
                        "effect": "local_state",
                    }
                ],
            },
        ],
    }
    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_responsive_split_widths_and_multiline_chat() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "builder",
                        "layout": _layout(
                            ("left", "navigation"),
                            ("main", "main"),
                            ("right", "inspector"),
                            pattern="workbench",
                        ),
                        "widgets": [
                            {
                                "id": "builder-chat",
                                "type": "ui.chat",
                                "area": "main",
                                "inputs": {
                                    "multiline": True,
                                    "composerRows": 4,
                                    "composerAutoGrow": True,
                                    "sendOnEnter": True,
                                    "sendOnCtrlEnter": True,
                                    "sendCommand": "voice.chat.user",
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_semantic_danger_action_button() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "project-overview",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "project-actions",
                                "type": "ui.actions",
                                "area": "main",
                                "inputs": {
                                    "variant": "stack",
                                    "buttons": [
                                        {
                                            "id": "archive",
                                            "label": "Archive",
                                            "icon": "archive-outline",
                                            "kind": "danger",
                                            "fill": "solid",
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)

    payload["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"][
        "buttons"
    ][0]["kind"] = "red"
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)

    payload["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"][
        "buttons"
    ][0]["kind"] = "danger"
    payload["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"][
        "buttons"
    ][0]["appearance"] = "danger"
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_unbounded_region_widths() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "builder",
                        "layout": {
                            **_layout(),
                            "regions": [
                                {
                                    "id": "main",
                                    "role": "main",
                                    "presentation": {
                                        "wide": "pane",
                                        "compact": "stack",
                                    },
                                    "size": {"preferredPx": 2500},
                                }
                            ],
                        },
                        "widgets": [],
                    }
                }
            }
        },
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_dotted_widget_properties() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "invalid-form",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "form",
                                "type": "ui.form",
                                "area": "main",
                                "inputs": {
                                    "fields": [{"id": "title", "type": "shortText"}]
                                },
                                "inputs.secondaryActions": [
                                    {"id": "cancel", "label": "Cancel"}
                                ],
                            }
                        ],
                    }
                }
            }
        },
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_validates_widgets_inside_application_modals() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "catalog",
                        "layout": _layout(),
                        "widgets": [
                            {"id": "catalog", "type": "ui.list", "area": "main"}
                        ],
                    }
                },
                "modals": {
                    "edit_modal": {
                        "schema": {
                            "id": "edit_modal",
                            "layout": _layout(("modal", "main")),
                            "widgets": [
                                {
                                    "id": "edit_form",
                                    "type": "ui.form",
                                    "area": "modal",
                                    "inputs": {
                                        "fields": [{"id": "title", "type": "shortText"}]
                                    },
                                    "inputs.secondaryActions": [
                                        {"id": "cancel", "label": "Cancel"}
                                    ],
                                }
                            ],
                        }
                    }
                },
            }
        },
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_details_image_mapping() -> None:
    schema = _load_schema()
    payload = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "catalog-detail",
                        "layout": _layout(
                            ("main", "collection"),
                            ("details", "detail"),
                            pattern="collection-detail",
                        ),
                        "widgets": [
                            {
                                "id": "detail",
                                "type": "item.details",
                                "area": "details",
                                "inputs": {
                                    "selectedStateKey": "selectedId",
                                    "imageKey": "media.url",
                                    "initialsKey": "owner.initials",
                                    "imageAltKey": "title",
                                    "imageRatio": "4 / 3",
                                },
                            }
                        ],
                    }
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_staged_load_hints() -> None:
    schema = _load_schema()
    payload = {
        "apps": [
            {
                "id": "prompt_ide",
                "title": "Prompt IDE",
                "load": {
                    "structure": "visible",
                    "data": "interaction",
                    "focus": "primary",
                },
            }
        ],
        "widgets": [
            {
                "id": "chat_widget",
                "type": "ui.chat",
                "load": {
                    "structure": "visible",
                    "data": "deferred",
                    "focus": "off_focus",
                    "offFocusReadyState": "hydrating",
                },
            }
        ],
        "registry": {
            "modals": {
                "prompt_modal": {
                    "title": "Prompt",
                    "load": {
                        "structure": "interaction",
                        "data": "deferred",
                        "focus": "off_focus",
                        "offFocusReadyState": "hydrating",
                    },
                    "schema": {
                        "id": "prompt_modal",
                        "load": {
                            "structure": "interaction",
                            "data": "deferred",
                            "focus": "off_focus",
                        },
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "prompt_widget",
                                "type": "ui.chat",
                                "area": "main",
                                "load": {
                                    "structure": "visible",
                                    "data": "deferred",
                                    "focus": "off_focus",
                                },
                            }
                        ],
                    },
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_stream_receivers_and_stream_data_sources() -> None:
    schema = _load_schema()
    payload = {
        "webio": {
            "receivers": {
                "telemetry_feed": {
                    "mode": "append",
                    "collectionKey": "items",
                    "dedupeBy": "id",
                    "maxItems": 120,
                    "initialState": {"items": []},
                    "transport": "hub",
                    "snapshotPolicy": "on_subscribe",
                    "sequenceField": "seq",
                    "updatedAtField": "updated_at",
                    "budget": {
                        "maxPayloadBytes": 8192,
                        "maxPublishHz": 2,
                        "coalesceMs": 250,
                        "maxFanout": 8,
                        "maxSnapshotHz": 0.2,
                    },
                    "guardVisibility": {
                        "degradedState": "Telemetry stream paused",
                        "log": "service.telemetry_skill.runtime.log",
                        "quarantine": True,
                        "metric": "webio.stream.telemetry_feed.suppressed",
                    },
                    "route": {
                        "kind": "stream",
                        "surface": "widget:telemetry",
                        "owner": "telemetry_skill",
                        "firstPaint": "empty telemetry list",
                        "recovery": "request bounded snapshot on subscribe",
                        "updateSource": ["telemetry.sampled"],
                    },
                }
            }
        },
        "widgets": [
            {
                "id": "telemetry_widget",
                "type": "ui.jsonViewer",
                "area": "main",
                "dataSource": {
                    "kind": "stream",
                    "receiver": "telemetry_feed",
                    "scope": "shared",
                },
            }
        ],
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_runtime_data_sources_and_auto_actions() -> None:
    schema = _load_schema()
    payload = {
        "apps": [
            {
                "id": "runtime_app",
                "title": "Runtime",
                "subtitle": "Runtime-backed UI",
                "icon": "pulse-outline",
                "launchModal": "runtime_modal",
                "action": {"openModal": "runtime_modal"},
            }
        ],
        "registry": {
            "modals": {
                "runtime_modal": {
                    "schema": {
                        "id": "runtime_modal",
                        "initialState": {"poll": "on"},
                        "autoActions": [
                            {
                                "id": "runtime_tick",
                                "intervalMs": 2500,
                                "enabledIf": "$state.poll === 'on'",
                                "action": {
                                    "on": "interval",
                                    "type": "callSkill",
                                    "target": "runtime_skill.refresh",
                                    "params": {"reason": "auto"},
                                },
                            }
                        ],
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "skill_data",
                                "type": "ui.jsonViewer",
                                "area": "main",
                                "dataSource": {
                                    "kind": "skill",
                                    "name": "runtime_skill.snapshot",
                                },
                            },
                            {
                                "id": "api_data",
                                "type": "ui.jsonViewer",
                                "area": "main",
                                "dataSource": {
                                    "kind": "api",
                                    "url": "/api/node/status",
                                    "method": "GET",
                                },
                            },
                            {
                                "id": "static_data",
                                "type": "ui.jsonViewer",
                                "area": "main",
                                "dataSource": {"kind": "static", "value": {"ok": True}},
                            },
                        ],
                    }
                }
            }
        },
        "contributions": [
            {
                "extensionPoint": "desktop.apps",
                "type": "app",
                "id": "runtime_app",
                "title": "Runtime",
                "subtitle": "Runtime-backed UI",
                "icon": "pulse-outline",
                "launchModal": "runtime_modal",
                "action": {"openModal": "runtime_modal"},
                "autoInstall": True,
            }
        ],
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_modal_domain_and_ownership_contract() -> None:
    schema = _load_schema()
    payload = {
        "interface": {
            "schema": "adaos.ui.skill_interface.v1",
            "defaultView": "demo.notes.list",
            "views": {
                "demo.notes.list": {"surfaces": ["modal"], "params": {}},
                "demo.note.edit": {
                    "surfaces": ["modal"],
                    "params": {"note_id": {"type": "string", "required": True}},
                },
            },
        },
        "registry": {
            "modals": {
                "demo_modal": {
                    "implements": ["demo.notes.list", "demo.note.edit"],
                    "schema": {
                        "id": "demo_modal",
                        "layout": _layout(),
                        "interface": {
                            "schema": "adaos.ui.modal.interface.v1",
                            "defaultRoute": "notes.list",
                            "history": {"url": True, "mode": "push"},
                            "domain": {
                                "schema": "adaos.ui.modal_domain.v1",
                                "defaultState": "notes.list",
                                "stateKey": "demoRoute",
                                "states": {
                                    "notes.list": {
                                        "kind": "collection",
                                        "route": "notes.list",
                                        "view": "demo.notes.list",
                                    },
                                    "note.edit": {
                                        "kind": "entity",
                                        "route": "note.edit",
                                        "view": "demo.note.edit",
                                        "entity": {
                                            "type": "note",
                                            "idParam": "note_id",
                                        },
                                    },
                                },
                            },
                            "ownership": {
                                "schema": "adaos.ui.state_ownership.v1",
                                "domainState": {
                                    "owner": "skill:demo_skill",
                                    "store": "skill_memory",
                                },
                                "routeState": {
                                    "owner": "browser",
                                    "scope": "modal",
                                    "keys": ["selectedId"],
                                },
                                "viewState": {"owner": "browser", "scope": "modal"},
                                "persistence": {
                                    "owner": "skill:demo_skill",
                                    "ack": "tool:demo_skill.save_note",
                                },
                            },
                            "routes": {
                                "notes.list": {"view": "demo.notes.list", "params": {}},
                                "note.edit": {
                                    "view": "demo.note.edit",
                                    "params": {
                                        "note_id": {"type": "string", "required": True}
                                    },
                                },
                            },
                        },
                        "widgets": [],
                    },
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_interaction_resources_and_action_feedback() -> None:
    schema = _load_schema()
    payload = {
        "resources": {
            "weather.current": {
                "kind": "svg",
                "path": "assets/icons/current.svg",
                "mime": "image/svg+xml",
                "cacheKey": "sha256:abc123",
                "delivery": "core",
            },
            "weather.preview": {
                "kind": "image",
                "path": "assets/preview.webp",
                "mime": "image/webp",
                "alt": "Weather preview",
            },
        },
        "apps": [
            {
                "id": "weather_app",
                "title": "Weather",
                "icon": "resource:weather.current",
                "launchModal": "weather_modal",
            }
        ],
        "registry": {
            "modals": {
                "weather_modal": {
                    "title": "Weather",
                    "loading": {
                        "statePath": "data/weather/current",
                        "loadingText": "Loading weather...",
                        "skeleton": "card",
                        "timeoutMs": 9000,
                    },
                    "schema": {
                        "id": "weather_modal",
                        "layout": _layout(),
                        "interaction": {
                            "initialFocus": {
                                "ref": "widget:weather-city-input",
                                "strategy": "restore_or_first",
                            },
                            "submit": {
                                "defaultAction": "weather.search",
                                "enterKey": "submit",
                                "scope": "focused_form",
                            },
                        },
                        "widgets": [
                            {
                                "id": "weather-preview",
                                "type": "visual.image",
                                "area": "main",
                                "dataSource": {
                                    "kind": "resource",
                                    "resource": "weather.preview",
                                },
                                "loading": {
                                    "skeleton": "card",
                                    "emptyText": "No preview yet",
                                },
                            },
                            {
                                "id": "weather-city-input",
                                "type": "input.text",
                                "area": "main",
                                "inputs": {
                                    "bindField": "city",
                                    "commitMode": "manual",
                                    "saveLabel": "Search",
                                },
                                "interaction": {"defaultAction": "weather.search"},
                                "actions": [
                                    {
                                        "id": "weather.search",
                                        "on": "change",
                                        "type": "callHost",
                                        "target": "skill.event.publish",
                                        "params": {
                                            "event_type": "weather.location.requested",
                                            "payload": {
                                                "city": "$event.value",
                                                "request_id": "$client.requestId",
                                            },
                                        },
                                        "feedback": {
                                            "pending": {
                                                "disable": True,
                                                "label": "Searching...",
                                                "icon": "sync-outline",
                                            },
                                            "observe": {
                                                "kind": "y",
                                                "path": "data/weather/current",
                                                "scope": "node",
                                                "timeoutMs": 9000,
                                                "match": {
                                                    "request_id": "$client.requestId",
                                                    "pending": False,
                                                },
                                                "advanceFields": [
                                                    "request_id",
                                                    "updated_at",
                                                    "pending",
                                                ],
                                            },
                                            "timeout": {
                                                "state": "degraded",
                                                "message": "Weather update timed out",
                                            },
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                }
            }
        },
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_validates_open_url_actions() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "attachments",
                "type": "ui.list",
                "actions": [
                    {
                        "on": "click:open",
                        "type": "openUrl",
                        "params": {
                            "url": "$event.url",
                            "target": "_blank",
                            "download": True,
                        },
                    }
                ],
            }
        ],
    }

    Draft202012Validator(schema).validate(payload)

    broken = {
        "widgets": [
            {
                "id": "attachments",
                "type": "ui.list",
                "actions": [
                    {
                        "on": "click:open",
                        "type": "openUrl",
                        "params": {"target": "_blank"},
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(broken)


def test_webui_schema_accepts_google_forms_like_form_fields() -> None:
    schema = _load_schema()
    payload = {
        "registry": {
            "modals": {
                "survey_modal": {
                    "schema": {
                        "id": "survey_modal",
                        "layout": _layout(),
                        "widgets": [
                            {
                                "id": "survey",
                                "type": "ui.form",
                                "area": "main",
                                "inputs": {
                                    "submitLabel": "Send",
                                    "fields": [
                                        {
                                            "id": "intro",
                                            "type": "section",
                                            "title": "Feedback",
                                        },
                                        {
                                            "id": "name",
                                            "type": "shortText",
                                            "label": "Name",
                                            "required": True,
                                            "validation": {"minLength": 2},
                                        },
                                        {
                                            "id": "comment",
                                            "type": "paragraph",
                                            "label": "Comment",
                                        },
                                        {
                                            "id": "segment",
                                            "type": "multipleChoice",
                                            "label": "Segment",
                                            "options": [
                                                {
                                                    "label": "Builder",
                                                    "value": "builder",
                                                    "gotoSection": "builder_details",
                                                },
                                                {
                                                    "label": "Operator",
                                                    "value": "operator",
                                                },
                                            ],
                                        },
                                        {
                                            "id": "features",
                                            "type": "checkboxes",
                                            "label": "Features",
                                            "options": ["Forms", "Charts", "Tables"],
                                        },
                                        {
                                            "id": "priority",
                                            "type": "dropdown",
                                            "options": ["Low", "Medium", "High"],
                                        },
                                        {
                                            "id": "score",
                                            "type": "linearScale",
                                            "min": 1,
                                            "max": 5,
                                        },
                                        {
                                            "id": "rating",
                                            "type": "rating",
                                            "ratingMax": 5,
                                        },
                                        {
                                            "id": "matrix_single",
                                            "type": "singleChoiceGrid",
                                            "rows": ["UX", "Runtime"],
                                            "columns": ["Bad", "OK", "Good"],
                                        },
                                        {
                                            "id": "matrix_multi",
                                            "type": "checkboxGrid",
                                            "rows": ["Prompt IDE", "Builder"],
                                            "columns": ["Fast", "Useful"],
                                        },
                                        {"id": "day", "type": "date"},
                                        {"id": "time", "type": "time"},
                                        {"id": "window", "type": "dateRange"},
                                        {"id": "time_window", "type": "time_range"},
                                        {
                                            "id": "attachment",
                                            "type": "fileUpload",
                                            "accept": ".json",
                                            "maxFiles": 2,
                                        },
                                        {
                                            "id": "note",
                                            "type": "staticContent",
                                            "markdown": "Thanks.",
                                        },
                                    ],
                                },
                                "actions": [
                                    {
                                        "on": "submit",
                                        "type": "callHost",
                                        "target": "survey.submit",
                                    },
                                    {
                                        "on": "save_draft",
                                        "type": "callHost",
                                        "target": "survey.save_draft",
                                    },
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_unknown_form_field_type() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "broken_form",
                "type": "ui.form",
                "inputs": {
                    "fields": [
                        {"id": "unknown", "type": "planetScale"},
                    ]
                },
            }
        ]
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_frame_viewer_media_surface_contract() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "slideshow_widget",
                "title": "ReDevice slideshow",
                "type": "visual.frameViewer",
                "dataSource": {
                    "kind": "stream",
                    "receiver": "slideshow.session",
                    "nodeId": "$state.nodeId",
                },
                "inputs": {
                    "imageField": "image.src",
                    "fullscreenMediaField": "image.fullscreen_media",
                    "prefetchMediaField": "image.next_media",
                    "aspectRatio": "16 / 9",
                    "fullscreenOnClick": True,
                    "nativeFullscreen": True,
                    "retainLastImageOnEmpty": True,
                    "emptyText": "Start slideshow to show the current photo.",
                    "headerActions": [
                        {"id": "play", "label": "Play", "icon": "play-outline"},
                        {
                            "id": "fav",
                            "label": "Favorite",
                            "icon": "star-outline",
                            "labelField": "favorite_label",
                            "iconField": "favorite_icon",
                            "idField": "favorite_action",
                        },
                    ],
                    "fullscreenActions": [
                        {
                            "id": "close",
                            "label": "Close",
                            "icon": "close-outline",
                            "local": "closeFullscreen",
                        }
                    ],
                    "keyboardActions": {
                        "ArrowLeft": "next",
                        "ArrowRight": "prev",
                        "ArrowUp": "fav",
                    },
                    "swipeActions": {
                        "left": "next",
                        "right": "prev",
                        "up": "fav",
                        "down": "hide",
                    },
                    "metrics": [{"label": "Frame", "path": "frame.label"}],
                },
                "actions": [
                    {
                        "on": "click:play",
                        "type": "callSkill",
                        "target": "slideshow.control",
                        "params": {"action": "start"},
                    }
                ],
            }
        ],
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_invalid_stream_route_metadata() -> None:
    schema = _load_schema()
    payload = {
        "webio": {
            "receivers": {
                "telemetry_feed": {
                    "mode": "replace",
                    "route": {
                        "kind": "yjs",
                        "surface": "widget:telemetry",
                    },
                }
            }
        }
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_invalid_stream_budget() -> None:
    schema = _load_schema()
    payload = {
        "webio": {
            "receivers": {
                "telemetry_feed": {
                    "mode": "replace",
                    "budget": {
                        "maxPayloadBytes": 0,
                    },
                }
            }
        }
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_scheduler_specific_load_details() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "chat_widget",
                "type": "ui.chat",
                "load": {"structure": "visible", "scheduler": "critical_path"},
            }
        ]
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_stream_receiver_without_mode() -> None:
    schema = _load_schema()
    payload = {
        "webio": {
            "receivers": {
                "telemetry_feed": {
                    "collectionKey": "items",
                }
            }
        }
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_literal_collection_filter() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "cart",
                "type": "ui.list",
                "inputs": {
                    "filters": [
                        {"key": "quantity", "operator": "gt", "value": 0},
                    ]
                },
            }
        ]
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_state_selected_list_sort_and_conditional_action() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "catalog",
                "type": "ui.list",
                "inputs": {
                    "sort": {
                        "stateKey": "sort_by",
                        "options": {
                            "price_asc": {
                                "key": "price",
                                "direction": "asc",
                                "numeric": True,
                            },
                            "price_desc": {
                                "key": "price",
                                "direction": "desc",
                                "numeric": True,
                            },
                        },
                    }
                },
                "actions": [
                    {
                        "on": "select",
                        "enabledIf": "$state.detailMode === 'modal'",
                        "type": "openModal",
                        "params": {"modalId": "product_details"},
                    }
                ],
            }
        ]
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_toggle_and_nested_list_identity() -> None:
    schema = _load_schema()
    payload = {
        "widgets": [
            {
                "id": "installed-only",
                "type": "input.toggle",
                "area": "main",
                "inputs": {"label": "Installed only", "defaultValue": False},
                "actions": [
                    {
                        "on": "change",
                        "type": "updateState",
                        "params": {"installedOnly": "$event.checked"},
                    }
                ],
            },
            {
                "id": "applications",
                "type": "ui.list",
                "area": "main",
                "inputs": {
                    "itemIdKey": "application.application_id",
                    "titleKey": "application.display.title",
                },
            },
            {
                "id": "actions",
                "type": "ui.actions",
                "area": "main",
                "inputs": {
                    "buttons": [
                        {
                            "id": "remove",
                            "label": "Remove",
                            "kind": "danger",
                            "visibleIf": "$state.applicationRemovable == true",
                        }
                    ]
                },
            },
        ]
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_state_selected_full_surface_layout_variants() -> None:
    schema = _load_schema()
    payload = {
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "research_workbench",
                        "initialState": {"viewMode": "portfolio"},
                        "layout": _layout(
                            ("portfolio", "main"),
                            variants=[
                                _layout_variant(
                                    "direction",
                                    ("workspace", "main"),
                                    ("context", "inspector"),
                                    pattern="workbench",
                                    when="$state.viewMode === 'direction'",
                                ),
                                _layout_variant(
                                    "portfolio",
                                    ("portfolio", "main"),
                                    default=True,
                                ),
                            ],
                        ),
                        "widgets": [
                            {
                                "id": "directions",
                                "type": "ui.list",
                                "area": "portfolio",
                            },
                            {
                                "id": "discussion",
                                "type": "ui.chat",
                                "area": "workspace",
                            },
                            {
                                "id": "consensus",
                                "type": "static.markdown",
                                "area": "context",
                            },
                        ],
                    }
                }
            }
        }
    }

    Draft202012Validator(schema).validate(payload)


def test_webui_schema_rejects_ambiguous_layout_variant_without_when_or_default() -> (
    None
):
    schema = _load_schema()
    payload = {
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "invalid",
                        "layout": _layout(
                            variants=[_layout_variant("unknown", ("main", "main"))]
                        ),
                        "widgets": [],
                    }
                }
            }
        }
    }

    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)


def test_webui_schema_accepts_generic_outline_detail_navigation() -> None:
    schema = _load_schema()
    payload = {
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "project_workbench",
                        "layout": _layout(
                            ("navigation", "navigation"),
                            ("detail", "main"),
                            pattern="master-detail",
                        ),
                        "widgets": [
                            {
                                "id": "outline",
                                "type": "navigation.outline",
                                "area": "navigation",
                                "dataSource": {
                                    "kind": "static",
                                    "value": {"nodes": []},
                                },
                                "inputs": {
                                    "stateKey": "selectedNodeId",
                                    "idKey": "node_id",
                                    "parentIdKey": "parent_id",
                                    "kindKey": "kind",
                                    "targetKey": "target",
                                    "badgeKey": "badge",
                                    "errorKey": "error",
                                    "maxNodes": 2000,
                                },
                                "actions": [
                                    {
                                        "on": "select",
                                        "type": "updateState",
                                        "params": {
                                            "selectedNodeId": "$event.id",
                                            "selectedTarget": "$event.target",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }

    Draft202012Validator(schema).validate(payload)

    del payload["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"][
        "stateKey"
    ]
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(payload)
