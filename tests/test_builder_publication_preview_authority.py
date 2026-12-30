import copy
import json
from types import SimpleNamespace

import pytest
from test_builder_generation_authoring import ready_result
from test_builder_workflow import workflow_project as _workflow_project

from adaos.sdk.builder import prototype
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.scenario.webspace_components.builder_publication import (
    WebspaceBuilderPublicationService,
)

workflow_project = _workflow_project


@pytest.fixture
def committed(workflow_project, tmp_path, monkeypatch):
    workflow, root = workflow_project
    monkeypatch.setattr(
        "adaos.services.runtime_paths.current_state_dir", lambda: workflow.state_dir
    )
    monkeypatch.setattr("adaos.sdk.builder.workflow._service", lambda: workflow)
    monkeypatch.setattr("adaos.sdk.access.require", lambda capability: None)
    arguments = ready_result(workflow, tmp_path / "jobs")
    prepared = prototype.prepare_generation_publication(**arguments)
    prototype.commit_generation_publication(
        **arguments, publication_ref=prepared["publication_ref"]
    )
    legacy = root / "ui_revisions" / (prepared["revision"] + ".json")
    legacy.write_text(
        json.dumps(
            {
                "after_webui": {
                    "ui": {
                        "application": {
                            "desktop": {
                                "pageSchema": {
                                    "id": "forged",
                                    "title": "Unaccepted legacy override",
                                    "widgets": [
                                        {"id": "forged-only", "type": "ui.form"}
                                    ],
                                }
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    operations = SimpleNamespace(
        clone_json_like=copy.deepcopy,
        scenarios_loader=SimpleNamespace(
            scenario_root_for_space=lambda *args: root,
            read_content=lambda *args, **kwargs: pytest.fail(
                "Accepted Preview fell back to mutable source"
            ),
        ),
    )
    return workflow, root, prepared, operations


def preview(prepared, operations):
    return WebspaceBuilderPublicationService().preview_content_override(
        "recipes",
        stage="prototype",
        revision=prepared["revision"],
        label=None,
        operations=operations,
    )


def test_committed_preview_cannot_be_replaced_by_same_revision_legacy_file(committed):
    _, root, prepared, operations = committed
    projection = prototype.generation_publication_projection(
        publication_ref=prepared["publication_ref"]
    )
    expected = projection["webui"]
    before = (root / "ui_revisions" / (prepared["revision"] + ".json")).read_bytes()
    rendered, space, _ = preview(prepared, operations)
    page = rendered["ui"]["application"]["desktop"]["pageSchema"]
    # Runtime-only locale enrichments come from the exact retained
    # publication; canonical choice values and owner bytes stay exact.
    def without_projection(row, original):
        if isinstance(row, list):
            return [without_projection(a,b) for a,b in zip(row,original,strict=True)]
        if isinstance(row, dict):
            result={}
            for key,value in row.items():
                if key=="translations" and key not in original:
                    assert all(projection["locale_dictionaries"][locale][row["key"]]==text for locale,text in value.items())
                elif key=="valueLabelI18n" and key not in original:
                    prefix = original["valueI18nPrefix"]
                    expected_specs = {}
                    for token, label in original["valueLabels"].items():
                        source_key = prefix + token
                        translations = {lang: dictionary[source_key] for lang, dictionary in projection["locale_dictionaries"].items()
                                        if source_key in dictionary}
                        if translations:
                            expected_specs[token] = {"key": source_key, "fallback": label, "translations": translations}
                    assert expected_specs and value == expected_specs
                else:
                    result[key]=without_projection(value,original[key])
            return result
        return row
    original_widgets=expected["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
    assert without_projection(page["widgets"],original_widgets)==original_widgets
    assert prototype.generation_publication_projection(publication_ref=prepared["publication_ref"])==projection
    assert page["_adaos"]["releaseStage"] == "ALPHA" and space == "dev"
    assert (
        root / "ui_revisions" / (prepared["revision"] + ".json")
    ).read_bytes() == before


def test_missing_committed_snapshot_cannot_use_existing_legacy_preview(committed):
    workflow, _, prepared, operations = committed
    store = PrototypePublications(workflow.state_dir)
    store._path(prepared["publication_ref"]).unlink()
    with pytest.raises(ValueError):
        preview(prepared, operations)


def test_committed_preview_does_not_require_runtime_dev_source_lookup(committed):
    _, _, prepared, operations = committed

    def unavailable(*args):
        raise FileNotFoundError("controlled unavailable DEV source")

    operations.scenarios_loader.scenario_root_for_space = unavailable
    rendered, space, _ = preview(prepared, operations)
    assert (
        rendered["ui"]["application"]["desktop"]["pageSchema"]["_adaos"]["releaseStage"]
        == "ALPHA"
    )
    assert space == "dev"


def test_unpinned_prototype_preview_resolves_the_committed_current_revision(committed):
    _, _, prepared, operations = committed
    rendered, space, _ = WebspaceBuilderPublicationService().preview_content_override(
        "recipes", stage="prototype", revision=None, label=None, operations=operations
    )
    page = rendered["ui"]["application"]["desktop"]["pageSchema"]
    assert page["_adaos"]["materialization"]["revision"] == prepared["revision"]
    assert page["_adaos"]["releaseStage"] == "ALPHA" and space == "dev"


def test_inconsistent_committed_head_cannot_downgrade_to_unpinned_dev_source(committed):
    workflow, _, _, operations = committed
    state = workflow._read_state("scenario", "recipes")
    state["workflow"]["prototype"]["head_revision"] = "999"
    workflow._write_state("scenario", "recipes", state)
    with pytest.raises(ValueError):
        WebspaceBuilderPublicationService().preview_content_override(
            "recipes",
            stage="prototype",
            revision=None,
            label=None,
            operations=operations,
        )

def test_exact_preview_uses_retained_locale_projection_not_mutable_dev_sidecar(committed):
    _,root,prepared,operations=committed
    projection=prototype.generation_publication_projection(publication_ref=prepared["publication_ref"])
    history=prototype.read_revision("scenario","recipes",prepared["revision"])
    assert history["locale_dictionaries"]==projection["locale_dictionaries"]
    assert history["after_webui"]==projection["webui"]
    title=projection["webui"]["ui"]["application"]["desktop"]["pageSchema"]["title_i18n"]
    (root/"assets/i18n").mkdir(parents=True,exist_ok=True)
    (root/"assets/i18n/ru.json").write_text(json.dumps({title["key"]:"Forged locale"}),encoding="utf-8")
    content, _, _ = preview(prepared, operations)
    actual=content["ui"]["application"]["desktop"]["pageSchema"]["title_i18n"]["translations"]
    expected={locale:dictionary[title["key"]] for locale,dictionary in projection["locale_dictionaries"].items()
              if title["key"] in dictionary}
    assert actual==expected and "Forged locale" not in actual.values()
