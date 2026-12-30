from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.ui_studio import (
    CONTEXT_LIMIT_BYTES,
    BuilderUIStudioError,
    BuilderUIStudioService,
    compact_webui_inventory,
    retouch_benchmark_intent,
    validate_ui_studio_intent,
)
from adaos.services.scenario.webspace_components.builder_publication import (
    WebspaceBuilderPublicationService,
)


ABI_ROOT = Path(__file__).resolve().parents[1] / "src" / "adaos" / "abi"


def _region(region_id: str, role: str) -> dict:
    return {
        "id": region_id,
        "role": role,
        "presentation": {"wide": "pane", "compact": "stack"},
    }


def _webui() -> dict:
    layout = {
        "version": 2,
        "pattern": "dashboard",
        "density": "compact",
        "contentWidth": "bounded",
        "scroll": "page",
        "regions": [
            _region("heading", "toolbar"),
            _region("navigation", "toolbar"),
            _region("indicator", "utility"),
            _region("period", "utility"),
            _region("main", "main"),
        ],
        "variants": [
            {
                "id": "overview",
                "when": "$state.activeView === 'overview'",
                "pattern": "dashboard",
                "density": "compact",
                "contentWidth": "bounded",
                "regions": [
                    _region("heading", "toolbar"),
                    _region("navigation", "toolbar"),
                    _region("indicator", "utility"),
                    _region("period", "utility"),
                    _region("main", "main"),
                ],
            },
            {
                "id": "passport",
                "when": "$state.activeView === 'passport'",
                "pattern": "dashboard",
                "density": "compact",
                "contentWidth": "bounded",
                "regions": [
                    _region("heading", "toolbar"),
                    _region("navigation", "toolbar"),
                    _region("indicator", "utility"),
                    _region("period", "utility"),
                    _region("main", "main"),
                ],
            },
        ],
    }
    overview_source = {
        "kind": "skill",
        "name": "towns.overview",
        "params": {
            "indicator_id": "$state.indicatorId",
            "period": "$state.period",
            "search": "$state.search",
        },
        "resultPath": "items",
    }
    return {
        "schema": "adaos.webui.v1",
        "ui": {
            "version": "0.1.0",
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "towns",
                        "title": "Towns",
                        "initialState": {
                            "activeView": "overview",
                            "overviewMode": "map",
                            "selectedCityId": "one",
                            "indicatorId": "population",
                            "period": "2024",
                            "search": "",
                        },
                        "layout": layout,
                        "widgets": [
                            {
                                "id": "heading",
                                "type": "static.markdown",
                                "area": "heading",
                                "inputs": {"content": "## Towns"},
                            },
                            {
                                "id": "navigation",
                                "type": "ui.actions",
                                "area": "navigation",
                                "inputs": {
                                    "variant": "toolbar",
                                    "buttons": [
                                        {"id": "overview", "label": "Overview"},
                                        {"id": "passport", "label": "Passport"},
                                    ],
                                    "selectedStateKey": "activeView",
                                },
                                "actions": [
                                    {
                                        "id": "overview",
                                        "on": "click:overview",
                                        "type": "updateState",
                                        "params": {"activeView": "overview"},
                                    },
                                    {
                                        "id": "passport",
                                        "on": "click:passport",
                                        "type": "updateState",
                                        "params": {"activeView": "passport"},
                                    },
                                ],
                            },
                            {
                                "id": "indicator",
                                "type": "input.selector",
                                "area": "indicator",
                                "title": "Indicator",
                                "inputs": {
                                    "options": [
                                        {"value": "population", "label": "Population"}
                                    ],
                                    "value": "$state.indicatorId",
                                },
                                "actions": [
                                    {
                                        "on": "change",
                                        "type": "updateState",
                                        "params": {"indicatorId": "$event.value"},
                                    }
                                ],
                            },
                            {
                                "id": "period",
                                "type": "input.selector",
                                "area": "period",
                                "title": "Period",
                                "visibleIf": "$state.activeView === 'overview'",
                                "inputs": {
                                    "options": [{"value": "2024", "label": "2024"}],
                                    "value": "$state.period",
                                },
                                "actions": [
                                    {
                                        "on": "change",
                                        "type": "updateState",
                                        "params": {"period": "$event.value"},
                                    }
                                ],
                            },
                            {
                                "id": "filters",
                                "type": "ui.queryToolbar",
                                "area": "main",
                                "visibleIf": "$state.activeView === 'overview'",
                                "inputs": {
                                    "controls": [
                                        {
                                            "id": "search",
                                            "label": "Search",
                                            "kind": "search",
                                            "inputType": "search",
                                            "stateKey": "search",
                                        }
                                    ]
                                },
                            },
                            {
                                "id": "overview-mode",
                                "type": "ui.actions",
                                "area": "main",
                                "visibleIf": "$state.activeView === 'overview'",
                                "inputs": {
                                    "buttons": [
                                        {"id": "table", "label": "Table"},
                                        {"id": "map", "label": "Map"},
                                    ],
                                    "selectedStateKey": "overviewMode",
                                },
                            },
                            {
                                "id": "overview-table",
                                "type": "ui.table",
                                "area": "main",
                                "title": "Towns",
                                "visibleIf": "$state.activeView === 'overview' && $state.overviewMode === 'table'",
                                "dataSource": copy.deepcopy(overview_source),
                                "inputs": {
                                    "rowKey": "id",
                                    "selectedStateKey": "selectedCityId",
                                    "columns": [
                                        {"key": "name", "label": "Town"},
                                        {"key": "region", "label": "Region"},
                                        {"key": "value_label", "label": "Value"},
                                        {"key": "period", "label": "Period"},
                                        {"key": "unit", "label": "Unit"},
                                    ],
                                },
                                "actions": [
                                    {
                                        "on": "select",
                                        "type": "updateState",
                                        "params": {
                                            "selectedCityId": "$event.id",
                                            "activeView": "passport",
                                        },
                                    }
                                ],
                            },
                            {
                                "id": "overview-map",
                                "type": "visual.geoMap",
                                "area": "main",
                                "title": "Map",
                                "visibleIf": "$state.activeView === 'overview' && $state.overviewMode === 'map'",
                                "dataSource": {
                                    key: copy.deepcopy(value)
                                    for key, value in overview_source.items()
                                    if key != "resultPath"
                                },
                                "inputs": {
                                    "itemsPath": "items",
                                    "selectionValue": "key",
                                    "rowKey": "id",
                                    "stateKey": "selectedCityId",
                                    "latitudeField": "latitude",
                                    "longitudeField": "longitude",
                                    "labelField": "name",
                                    "publicKeyPath": "map.publicKey",
                                },
                                "actions": [
                                    {
                                        "on": "select",
                                        "type": "updateState",
                                        "params": {
                                            "selectedCityId": "$event.id",
                                            "activeView": "passport",
                                        },
                                    }
                                ],
                            },
                            {
                                "id": "passport-city",
                                "type": "item.details",
                                "area": "main",
                                "title": "Town passport",
                                "visibleIf": "$state.activeView === 'passport'",
                                "dataSource": {
                                    "kind": "skill",
                                    "name": "towns.passport",
                                    "params": {"city_id": "$state.selectedCityId"},
                                    "resultPath": "city",
                                },
                                "inputs": {
                                    "presentation": "section",
                                    "fields": [
                                        {"key": "name", "label": "Town"},
                                        {"key": "region", "label": "Region"},
                                    ],
                                },
                            },
                            {
                                "id": "history-chart",
                                "type": "visual.metricChart",
                                "area": "main",
                                "visibleIf": "$state.activeView === 'passport'",
                                "inputs": {},
                            },
                        ],
                    }
                }
            },
        },
    }


def _intent() -> dict:
    views = [
        ("heading", "header", 100, []),
        ("navigation", "navigation", 95, []),
        ("indicator", "control", 100, []),
        ("period", "control", 90, []),
        ("filters", "filters", 90, []),
        ("overview-map", "primary", 100, []),
        ("overview-table", "collection", 95, ["name", "region", "value_label"]),
        ("passport-city", "detail", 90, []),
    ]
    return {
        "schema": "adaos.builder.ui_studio_intent.v1",
        "intent_id": "ui-intent:towns-test",
        "project_ref": "scenario:towns",
        "profile_ref": "geo_explorer.v1",
        "base_revision": None,
        "goal": {
            "kind": "explore",
            "statement": "Explore towns without losing selection.",
            "primary_ref": "view:overview-map",
        },
        "views": [
            {
                "ref": f"view:{widget_id}",
                "widget_id": widget_id,
                "role": role,
                "priority": priority,
                **({"field_refs": fields} if fields else {}),
            }
            for widget_id, role, priority, fields in views
        ],
        "relations": [
            {
                "id": "map-table",
                "kind": "co_visible",
                "source_refs": ["view:overview-map"],
                "target_refs": ["view:overview-table"],
                "strength": "hard",
            },
            {
                "id": "selection-detail",
                "kind": "selection_drives",
                "source_refs": ["view:overview-map", "view:overview-table"],
                "target_refs": ["view:passport-city"],
                "strength": "hard",
            },
        ],
        "constraints": [
            {
                "id": "preserve",
                "rule": "preserve_data_contracts",
                "strength": "hard",
                "weight": 10,
                "refs": [],
            },
            {
                "id": "context",
                "rule": "bounded_context",
                "strength": "hard",
                "weight": 10,
                "refs": [],
            },
        ],
        "responsive": {
            "wide_min_px": 1180,
            "compact_strategy": "progressive_disclosure",
        },
        "provenance": {
            "kind": "benchmark",
            "source": "test",
            "model": None,
            "request_id": None,
        },
    }


@pytest.fixture
def studio(tmp_path: Path) -> tuple[BuilderUIStudioService, Path]:
    scenarios = tmp_path / "scenarios"
    projects = tmp_path / "projects"
    source = scenarios / "towns"
    source.mkdir(parents=True)
    projects.mkdir()
    (source / "scenario.yaml").write_text("id: towns\nversion: 0.1.0\n", encoding="utf-8")
    (source / "webui.json").write_text(
        json.dumps(_webui(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    revisions = source / "ui_revisions"
    revisions.mkdir()
    (revisions / "001.json").write_text("{}\n", encoding="utf-8")
    (revisions / "current.txt").write_text("001\n", encoding="utf-8")
    return (
        BuilderUIStudioService(
            state_dir=tmp_path / "state",
            dev_scenarios_root=scenarios,
            dev_projects_root=projects,
        ),
        source,
    )


def test_approved_style_transfers_to_another_application(studio):
    service, source = studio
    requests = []

    def submit(**request):
        requests.append(request)
        return {"job_id": "style-job"}

    service.submit = submit
    service.wait = lambda *args, **kwargs: {
        "status": "succeeded", "output_text": '{"density":"compact","emphasis":"quiet"}',
    }
    proposal = service.propose(project_ref="scenario:towns", prompt="Style: dense and quiet", model="test-model")
    experiment = proposal["experiment"]
    assert experiment["selected_option_id"] == "compact_quiet"
    assert {item["option_id"] for item in experiment["options"]} == {
        "compact_quiet", "compact_standard", "comfortable_quiet", "comfortable_standard",
    }
    assert all(item["evaluation"]["passed"] for item in experiment["options"])
    staged = service.stage(experiment["experiment_id"])
    approved = service.approve_projection(experiment["experiment_id"], "style", source_revision=staged["revision"])
    assert approved["style"] == {"density": "compact", "emphasis": "quiet"}
    assert (source / "ui_revisions" / "current.txt").read_text(encoding="utf-8").strip() == "001"

    second = source.parent / "meetings"
    second.mkdir()
    (second / "scenario.yaml").write_text("id: meetings\nversion: 0.1.0\n", encoding="utf-8")
    webui = _webui()
    widget = _widgets(webui)["overview-table"]
    widget["inputs"]["title"] = "Meetings"
    (second / "webui.json").write_text(json.dumps(webui), encoding="utf-8")
    transferred = service.propose(
        project_ref="scenario:meetings", prompt="Style: reuse " + approved["revision"], model="test-model",
    )
    assert transferred["model_calls"] == 0
    assert len(requests) == 1
    result = transferred["experiment"]
    assert result["intent"]["provenance"]["request_id"] == approved["revision"]
    candidate = _widgets(service.candidate(result["experiment_id"]))["overview-table"]
    assert candidate["inputs"]["title"] == "Meetings"
    assert candidate["inputs"]["rowDensity"] == "compact"
    assert candidate["dataSource"] == widget["dataSource"]
    assert candidate["actions"] == widget["actions"]


def _widgets(document: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}

    def visit(items):
        for item in items or []:
            result[item["id"]] = item
            visit(item.get("children"))

    visit(document["ui"]["application"]["desktop"]["pageSchema"]["widgets"])
    return result


def test_studio_compiles_scores_and_stages_without_advancing_current(
    studio: tuple[BuilderUIStudioService, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, source = studio
    experiment = service.create_experiment(_intent())

    assert experiment["selected_option_id"] == "atlas"
    scores = {item["option_id"]: item["evaluation"]["score"] for item in experiment["options"]}
    assert scores["atlas"] > scores["registry"] >= 80
    assert all(item["evaluation"]["hard_failures"] == 0 for item in experiment["options"])
    assert experiment["context_budget"]["input_bytes"] < CONTEXT_LIMIT_BYTES

    candidate = service.candidate(experiment["experiment_id"])
    schema = json.loads((ABI_ROOT / "webui.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(candidate)
    page = candidate["ui"]["application"]["desktop"]["pageSchema"]
    overview = next(item for item in page["layout"]["variants"] if item["id"] == "overview")
    assert overview["pattern"] == "master-detail"
    assert {item["id"] for item in overview["regions"]} >= {
        "studio-primary",
        "studio-secondary",
        "studio-inspector",
    }
    widgets = _widgets(candidate)
    assert widgets["overview-map"]["visibleIf"] == "$state.activeView === 'overview'"
    assert widgets["overview-table"]["visibleIf"] == "$state.activeView === 'overview'"
    assert [item["key"] for item in widgets["overview-table"]["inputs"]["columns"]] == [
        "name",
        "region",
        "value_label",
    ]
    assert all(
        item["sortable"] is True
        for item in widgets["overview-table"]["inputs"]["columns"]
    )
    assert widgets["history-chart"]["inputs"]["showSummary"] is False
    for widget_id in ("overview-map", "overview-table"):
        params = widgets[widget_id]["actions"][0]["params"]
        assert params["selectedCityId"] == "$event.id"
        assert "activeView" not in params
    assert widgets["ui-studio-selection-actions"]["actions"][0]["params"] == {
        "activeView": "passport"
    }

    staged = service.stage(experiment["experiment_id"])
    assert staged["current_pointer_unchanged"] is True
    assert (source / "ui_revisions" / f"{staged['revision']}.json").is_file()
    assert (source / "ui_revisions" / "current.txt").read_text(encoding="utf-8") == "001\n"
    admitted = service.read_staged_revision("towns", staged["revision"])
    assert admitted["after_webui"] == candidate

    monkeypatch.setattr(
        BuilderUIStudioService,
        "from_context",
        classmethod(lambda cls: service),
    )
    rendered, source_space, application = WebspaceBuilderPublicationService().preview_content_override(
        "towns",
        stage="prototype",
        revision=staged["revision"],
        label="UI Studio test",
        operations=SimpleNamespace(
            clone_json_like=copy.deepcopy,
            scenarios_loader=SimpleNamespace(
                read_content=lambda *args, **kwargs: pytest.fail(
                    "admitted EXP Preview fell back to mutable scenario source"
                )
            ),
        ),
    )
    assert source_space == "dev"
    assert application == admitted.get("application")
    assert _widgets(rendered)["overview-map"]["sizing"] == "fill"


def test_project_and_primary_scenario_restore_the_same_latest_experiment(
    studio: tuple[BuilderUIStudioService, Path],
) -> None:
    service, _source = studio
    project = Path(service.dev_projects_root or "") / "towns"
    project.mkdir()
    (project / "project.yaml").write_text(
        "id: towns\ncomponents:\n  owned:\n    - ref: scenario:towns\n      role: primary\n",
        encoding="utf-8",
    )
    intent = _intent()
    intent["project_ref"] = "project:towns"

    experiment = service.create_experiment(intent)

    assert experiment["project_ref"] == "scenario:towns"
    assert service.latest("project:towns")["experiment"]["experiment_id"] == experiment["experiment_id"]
    assert service.latest("scenario:towns")["experiment"]["experiment_id"] == experiment["experiment_id"]


def test_staged_revision_rejects_mutated_exp_file(
    studio: tuple[BuilderUIStudioService, Path],
) -> None:
    service, source = studio
    experiment = service.create_experiment(_intent())
    staged = service.stage(experiment["experiment_id"])
    revision_path = source / "ui_revisions" / f"{staged['revision']}.json"
    value = json.loads(revision_path.read_text(encoding="utf-8"))
    value["after_webui"]["ui"]["application"]["desktop"]["pageSchema"][
        "title"
    ] = "Forged"
    revision_path.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(BuilderUIStudioError, match="authority mismatch"):
        service.read_staged_revision("towns", staged["revision"])


def test_preview_link_reopens_its_revision_in_current_workspace(
    studio: tuple[BuilderUIStudioService, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import ui_studio

    service, _source = studio
    experiment_id = service.create_experiment(_intent())["experiment_id"]
    revision = service.stage(experiment_id, "atlas")["revision"]
    source_id = "current-builder"
    monkeypatch.setattr(ui_studio, "_service", lambda: service)
    monkeypatch.setattr(ui_studio, "_link_source_webspace_id", lambda _source: source_id)

    def materialize(scenario_id, revision, *, source_webspace_id, via_owner):
        return {"ok": True, "target": {"scenario_id": scenario_id, "revision": revision},
                "preview_webspace_id": f"{source_webspace_id}-preview"}

    monkeypatch.setattr(ui_studio, "_materialize_preview", materialize)
    link = ui_studio.preview_link(experiment_id, revision)
    assert link == f"?ui_studio_experiment={experiment_id}&ui_studio_revision={revision}"
    service.stage(experiment_id, "registry")
    reopened = ui_studio.open_preview_link(experiment_id, revision, source_webspace_id="old-preview")
    assert reopened["staged_revision"] == revision
    assert reopened["preview"]["preview_webspace_id"] == "current-builder-preview"
    approved = service.approve_projection(experiment_id, "cards")
    assert ui_studio.open_preview_link(experiment_id, approved["revision"])["webui_digest"] == approved["webui_digest"]
    with pytest.raises(ValueError, match="does not belong"):
        ui_studio.open_preview_link("UIX-000000000000", revision)


@pytest.mark.parametrize("preferred", ["desktop", "desktop-dev", "desktop-dev-dev", "retired"])
def test_preview_link_uses_the_child_of_the_active_builder(monkeypatch, preferred):
    from adaos.sdk.builder import ui_studio
    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.workspaces import index
    from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW, BUILDER_SELF_HOST

    addresses = {"desktop": "web_desktop", "desktop-dev": "builder", "desktop-dev-dev": "natural_retouch"}
    relations = {
        "desktop": SimpleNamespace(target_webspace_id="desktop-dev", purpose=BUILDER_SELF_HOST),
        "desktop-dev": SimpleNamespace(target_webspace_id="desktop-dev-dev", purpose=BUILDER_PROJECT_PREVIEW),
    }

    def resolve_action(source, *, current_scenario_id):
        return "desktop-dev" if source == "desktop-dev-dev" else source

    def get_workspace(value):
        scenario = addresses.get(value)
        return SimpleNamespace(current_scenario_overlay=scenario, effective_home_scenario=None) if scenario else None

    registry = SimpleNamespace(get_outgoing=relations.get, require_preview_host=lambda host: host)
    workbench = SimpleNamespace(
        relationships=registry,
        resolve_action_source_webspace_id=resolve_action,
        resolve_candidate_materialization_host=lambda host: host,
    )
    monkeypatch.setattr(BuilderWorkbenchService, "from_context", lambda: workbench)
    monkeypatch.setattr(index, "get_workspace", get_workspace)

    assert ui_studio._link_source_webspace_id(preferred) == "desktop-dev"


def test_agreed_projection_replays_after_selection_and_base_advance(
    studio: tuple[BuilderUIStudioService, Path],
) -> None:
    service, source = studio
    experiment = service.create_experiment(_intent())
    experiment_id = experiment["experiment_id"]
    staged = service.stage(experiment_id, "atlas")
    review_webui = service.candidate(experiment_id, "atlas")
    candidate = _widgets(review_webui)
    review_page = review_webui["ui"]["application"]["desktop"]["pageSchema"]
    guide = review_page["meta"]["ui_studio"]["review"]
    assert candidate["overview-table"]["inputs"]["collectionPresentation"] == "table"
    assert candidate["overview-table"]["inputs"]["collectionPresentationStateKey"] == guide["presentation_state_key"]
    assert "ui-studio-collection-review" not in candidate
    assert guide["collection_area"] == candidate["overview-table"]["area"]
    alternate = next(item for item in review_page["layout"]["variants"] if item["id"] == "ui-studio-alternate-overview")
    assert next(region["id"] for region in alternate["regions"] if region["role"] == "main") == guide["collection_area"]

    choice = {"option_id": "registry", "source_revision": staged["revision"]}
    approved = service.approve_projection(experiment_id, "cards", **choice)
    assert service.approve_projection(experiment_id, "cards", **choice) == approved
    assert approved["option_id"] == "registry"
    assert (source / "ui_revisions" / "current.txt").read_text(encoding="utf-8").strip() == "001"
    sealed = service.read_staged_revision("towns", approved["revision"])
    widgets = _widgets(sealed["after_webui"])
    accepted_page = sealed["after_webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert "review" not in accepted_page["meta"]["ui_studio"]
    assert guide["layout_state_key"] not in accepted_page["initialState"]
    assert guide["presentation_state_key"] not in accepted_page["initialState"]
    overview = next(item for item in accepted_page["layout"]["variants"] if item["id"] == "overview")
    assert overview["regions"] == alternate["regions"]
    assert guide["layout_state_key"] not in overview["when"]
    assert all(item["id"] != alternate["id"] for item in accepted_page["layout"]["variants"])
    assert "ui-studio-collection-review" not in widgets
    table = widgets["overview-table"]
    assert table["inputs"]["collectionPresentation"] == "cards"
    assert "collectionPresentationStateKey" not in table["inputs"]
    assert table["dataSource"] == candidate["overview-table"]["dataSource"]
    assert table["actions"] == candidate["overview-table"]["actions"]

    service.select(experiment_id, "registry")
    (source / "ui_revisions" / "current.txt").write_text("002\n", encoding="utf-8")
    successor = service.create_experiment(_intent())
    assert successor["experiment_id"] != experiment_id
    assert service.latest("scenario:towns")["approved_projection"] == approved
    assert service.read_staged_revision("towns", approved["revision"]) == sealed
    with pytest.raises(BuilderUIStudioError, match="not the active staged option"):
        service.read_staged_revision("towns", staged["revision"])

    path = service.root / "experiments" / experiment_id / "projections" / f"{approved['revision']}.json"
    sealed["after_webui"]["ui"]["application"]["desktop"]["pageSchema"]["title"] = "Changed"
    path.write_text(json.dumps(sealed), encoding="utf-8")
    with pytest.raises(BuilderUIStudioError, match="projection authority mismatch"):
        service.read_staged_revision("towns", approved["revision"])


def test_workbench_review_keeps_the_workflow_and_replays_both_choices(
    studio: tuple[BuilderUIStudioService, Path],
) -> None:
    service, source = studio
    base = _webui()
    page = base["ui"]["application"]["desktop"]["pageSchema"]
    inspector = _region("inspector", "inspector")
    inspector["presentation"]["compact"] = "sheet"
    inspector["size"] = {"minPx": 320, "preferredPx": 370, "maxPx": 560, "resizable": True}
    page.update(
        layout={
            "version": 2, "pattern": "workbench", "density": "comfortable",
            "regions": [_region("toolbar", "toolbar"), _region("main", "main"), inspector],
        },
        initialState={"stage": "prepare", "photo": None, "result": None},
        widgets=[
            {
                "id": "editor_stage_tabs", "type": "navigation.tabs", "area": "toolbar",
                "inputs": {"selectedStateKey": "stage", "buttons": [{"id": "evaluate", "label": "Оценка"}]},
                "actions": [{"on": "click:evaluate", "type": "updateState", "params": {"stage": "evaluate"}}],
            },
            {
                "id": "viewer", "type": "layout.group", "area": "main",
                "children": [{"id": "image_compare", "type": "visual.imageCompare", "area": "viewer"}],
            },
            {
                "id": "history_results", "type": "ui.list", "area": "inspector",
                "visibleIf": "$state.photo && ($state.stage === 'evaluate')",
                "collection": {"display": "cards", "displayModeStateKey": "oldDisplay"},
                "actions": [{"on": "select", "type": "updateState", "params": {"result": "$event.id"}}],
            },
        ],
    )
    (source / "webui.json").write_text(json.dumps(base), encoding="utf-8")
    intent = retouch_benchmark_intent("scenario:towns")
    experiment = service.create_experiment(intent)
    assert [option["option_id"] for option in experiment["options"] if option["evaluation"]["passed"]] == ["canvas", "inspection"]
    experiment_id = experiment["experiment_id"]
    staged = service.stage(experiment_id, "canvas")
    preview = service.candidate(experiment_id)
    preview_page = preview["ui"]["application"]["desktop"]["pageSchema"]
    guide = preview_page["meta"]["ui_studio"]["review"]
    assert guide["primary_area"] == "main"
    assert guide["collection_context"] == {"state_key": "stage", "value": "evaluate", "label": "Оценка"}
    assert guide["presentation_default"] == "cards"
    assert preview_page["widgets"][2]["collection"]["displayModeStateKey"] == guide["presentation_state_key"]

    choice = {"option_id": "inspection", "source_revision": staged["revision"]}
    with pytest.raises(BuilderUIStudioError, match="unsupported list presentation"):
        service.approve_projection(experiment_id, "table", **choice)
    accepted = service.approve_projection(experiment_id, "list", **choice)
    assert service.approve_projection(experiment_id, "list", **choice) == accepted
    assert (source / "ui_revisions" / "current.txt").read_text(encoding="utf-8").strip() == "001"
    (source / "ui_revisions" / "current.txt").write_text("002\n", encoding="utf-8")
    service.create_experiment(intent)
    replay = service.read_staged_revision("towns", accepted["revision"])
    accepted_page = replay["after_webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert accepted_page["initialState"] == page["initialState"]
    assert "review" not in accepted_page["meta"]["ui_studio"]
    [layout] = accepted_page["layout"]["variants"]
    assert layout["id"] == "ui-studio-inspection" and layout["default"] is True and "when" not in layout
    assert next(region for region in layout["regions"] if region["id"] == "inspector")["size"]["preferredPx"] == 520
    assert accepted_page["widgets"][:2] == page["widgets"][:2]
    assert accepted_page["widgets"][2]["collection"] == {"display": "list"}
    assert accepted_page["widgets"][2]["actions"] == page["widgets"][2]["actions"]

    def submit(**request):
        context = json.loads(request["messages"][1]["content"])
        assert context["selected_profile"]["profile_ref"] == "workbench_review.v1"
        assert request["text"]["format"]["schema"]["properties"]["profile_ref"]["enum"] == ["workbench_review.v1"]
        return {"job_id": "job-workbench"}

    proposal = {
        "status": "proposed",
        "message": "",
        "profile_ref": "workbench_review.v1",
        "goal_kind": "compare",
        "primary_widget_id": "image_compare",
        "views": [
            {"widget_id": view["widget_id"], "role": view["role"], "priority": view["priority"], "field_refs": []}
            for view in intent["views"]
        ],
        "relations": [],
    }
    service.submit = submit
    service.wait = lambda *_args, **_kwargs: {"status": "succeeded", "output_text": json.dumps(proposal)}
    proposed = service.propose(project_ref="scenario:towns", prompt="Compare two images beside the history.", model="gpt-5")
    assert proposed["model_calls"] == 1
    assert [option["option_id"] for option in proposed["experiment"]["options"]] == ["canvas", "inspection"]
    assert service.latest("scenario:towns")["approved_projection"] == accepted


@pytest.mark.parametrize("case", ["builder", "pm"])
def test_conversation_workbench_explores_only_existing_pane_proportions(studio, case):
    service, source = studio
    fixtures = Path(__file__).resolve().parents[1] / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces"
    base = json.loads((fixtures / f"{case}.compiled.webui.json").read_text(encoding="utf-8"))
    (source / "webui.json").write_text(json.dumps(base), encoding="utf-8")
    page = _page_for_assertion(base)
    main = next(widget["id"] for widget in page["widgets"] if widget["area"] == "result")
    chat = f"{case}-dialogue"
    intent = {
        **_intent(),
        "profile_ref": "conversation_workbench.v1",
        "goal": {"kind": "operate", "statement": "Explore the dialogue and result proportions.", "primary_ref": f"view:{main}"},
        "views": [
            {"ref": f"view:{main}", "widget_id": main, "role": "primary", "priority": 100},
            {"ref": f"view:{chat}", "widget_id": chat, "role": "support", "priority": 80},
        ],
        "relations": [{"id": "co-visible", "kind": "co_visible", "source_refs": [f"view:{main}"],
                       "target_refs": [f"view:{chat}"], "strength": "hard"}],
    }
    experiment = service.create_experiment(intent)
    assert [row["option_id"] for row in experiment["options"] if row["evaluation"]["passed"]] == ["result", "dialogue"]
    assert experiment["base_revision"] == "001"
    with pytest.raises(BuilderUIStudioError, match="existing result and one dialogue"):
        service.create_experiment({**intent, "relations":[{**intent["relations"][0],"kind":"filters"}]})
    chosen = experiment["experiment_id"]
    for option, delta in (("result", -60), ("dialogue", 120)):
        actual = service.candidate(chosen, option)
        expected = copy.deepcopy(base)
        layout = _page_for_assertion(expected)["layout"]
        for shape in (layout, *layout["variants"]):
            for region in shape["regions"]:
                if region["id"] == "dialogue" and "result" in {row["id"] for row in shape["regions"]}:
                    size = region["size"]
                    size["preferredPx"] = max(size["minPx"], min(size.get("maxPx", 1600), size["preferredPx"] + delta))
        assert actual == expected
        staged = service.stage(chosen, option)
        assert service.read_staged_revision("towns", staged["revision"])["after_webui"] == expected
        assert (source / "ui_revisions/current.txt").read_text().strip() == "001"
        assert json.loads((source / "webui.json").read_text(encoding="utf-8")) == base
    with pytest.raises(BuilderUIStudioError, match="semantic layout"):
        service.approve_projection(chosen, "cards")
    # A new underlying source cannot accidentally reuse the staged EXP.
    (source / "ui_revisions/current.txt").write_text("002\n")
    with pytest.raises(BuilderUIStudioError, match="base changed"):
        service.read_staged_revision("towns", staged["revision"])

    def submit(**request):
        context = json.loads(request["messages"][1]["content"])
        assert context["selected_profile"]["profile_ref"] == "conversation_workbench.v1"
        assert request["text"]["format"]["schema"]["properties"]["profile_ref"]["enum"] == ["conversation_workbench.v1"]
        return {"job_id": "job-conversation-workbench"}

    proposal = {"status": "proposed", "message": "", "profile_ref": "conversation_workbench.v1",
        "goal_kind": "operate", "primary_widget_id": main,
        "views": [{**{k: view[k] for k in ("widget_id", "role", "priority")}, "field_refs": []}
                  for view in intent["views"]], "relations": []}
    service.submit = submit
    service.wait = lambda *_args, **_kwargs: {"status":"succeeded","output_text":json.dumps(proposal)}
    result = service.propose(project_ref="scenario:towns", prompt="Explore dialogue and result.", model="gpt-5")
    assert [row["option_id"] for row in result["experiment"]["options"] if row["evaluation"]["passed"]] == ["result", "dialogue"]


def _page_for_assertion(webui):
    return webui["ui"]["application"]["desktop"]["pageSchema"]


def test_inventory_is_bounded_even_when_widget_content_is_large() -> None:
    webui = _webui()
    webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"][
        "content"
    ] = "x" * (2 * 1024 * 1024)

    inventory = compact_webui_inventory(webui)

    assert inventory["input_bytes"] < CONTEXT_LIMIT_BYTES
    assert "x" * 1000 not in json.dumps(inventory)


def test_intent_rejects_unknown_relation_ref() -> None:
    intent = _intent()
    intent["relations"][0]["target_refs"] = ["view:missing"]

    with pytest.raises(BuilderUIStudioError, match="unknown views"):
        validate_ui_studio_intent(intent)


def test_ordinary_llm_proposes_only_intent_then_core_compiles(
    studio: tuple[BuilderUIStudioService, Path],
) -> None:
    service, _source = studio
    proposal = {
        "status": "proposed",
        "message": "Use a map-led workspace.",
        "profile_ref": "geo_explorer.v1",
        "goal_kind": "explore",
        "primary_widget_id": "overview-map",
        "views": [
            {"widget_id": "heading", "role": "header", "priority": 100, "field_refs": []},
            {"widget_id": "navigation", "role": "navigation", "priority": 95, "field_refs": []},
            {"widget_id": "indicator", "role": "control", "priority": 100, "field_refs": []},
            {"widget_id": "period", "role": "control", "priority": 90, "field_refs": []},
            {"widget_id": "filters", "role": "filters", "priority": 90, "field_refs": []},
            {"widget_id": "overview-map", "role": "primary", "priority": 100, "field_refs": []},
            {
                "widget_id": "overview-table",
                "role": "collection",
                "priority": 95,
                "field_refs": ["name", "region", "value_label"],
            },
            {"widget_id": "passport-city", "role": "detail", "priority": 90, "field_refs": []},
        ],
        "relations": [
            {
                "id": "map-table",
                "kind": "co_visible",
                "source_widget_ids": ["overview-map"],
                "target_widget_ids": ["overview-table"],
                "strength": "hard",
            },
            {
                "id": "selection-detail",
                "kind": "selection_drives",
                "source_widget_ids": ["overview-map", "overview-table"],
                "target_widget_ids": ["passport-city"],
                "strength": "hard",
            },
        ],
    }
    calls: list[dict] = []

    def submit(**kwargs):
        calls.append(kwargs)
        return {"job_id": "job-ui-studio"}

    def wait(job_id, **_kwargs):
        assert job_id == "job-ui-studio"
        return {
            "status": "succeeded",
            "output_text": json.dumps(proposal),
        }

    service.submit = submit
    service.wait = wait
    result = service.propose(
        project_ref="scenario:towns",
        prompt="Build a professional map-led analytical dashboard.",
        model="gpt-5",
    )

    assert result["model_calls"] == 1
    assert result["input_bytes"] < CONTEXT_LIMIT_BYTES
    assert result["experiment"]["intent"]["provenance"]["kind"] == "model"
    assert result["experiment"]["selected_option_id"] == "atlas"
    request_text = json.dumps(calls[0], ensure_ascii=False)
    assert "<html" not in request_text.lower()
    assert "webui json" in request_text.lower()
