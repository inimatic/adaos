from __future__ import annotations

import json
from types import SimpleNamespace

from adaos.services.scenarios import loader as scenarios_loader
from adaos.services.scenarios.loader import _resolve_ui_manifest


def test_installed_management_ui_uses_its_package_instead_of_workspace_edits(monkeypatch, tmp_path):
    from adaos.domain.artifact_release import ArtifactSourceRef
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, build_artifact_package

    manifest = "id: web_desktop\nversion: 0.3.106\nui:\n  manifest: webui.json\n"
    package_source = tmp_path / "sealed"
    package_source.mkdir()
    (package_source / "scenario.yaml").write_text(manifest, encoding="utf-8")
    (package_source / "webui.json").write_text(
        json.dumps({"ui": {"application": {"title": "Installed Management"}}}), encoding="utf-8",
    )
    artifact = build_artifact_package(
        package_source, kind="scenario", source_ref=ArtifactSourceRef(
            forge="local", repository="management-test", revision="a" * 40, path_scope=("scenarios/web_desktop/",),
        ),
    )
    package_dir = get_ctx().paths.state_dir() / "artifact_pipeline" / "packages"
    ContentAddressedPackageStore(package_dir).put(artifact.archive_bytes, expected_digest=artifact.ref.digest)
    monkeypatch.setattr(ApplicationStore, "get_installation", lambda *_: SimpleNamespace(
        status="active", installed_release_digest="sha256:" + "b" * 64,
    ))
    monkeypatch.setattr(ApplicationStore, "get_release", lambda *_: SimpleNamespace(
        project_release=SimpleNamespace(components=(artifact.ref,)),
    ))

    working_copy = tmp_path / "working"
    working_copy.mkdir()
    (working_copy / "scenario.yaml").write_text(manifest, encoding="utf-8")
    (working_copy / "webui.json").write_text(
        json.dumps({"ui": {"application": {"title": "Management draft"}}}), encoding="utf-8",
    )
    monkeypatch.setattr(scenarios_loader, "_candidate_roots", lambda *_: (working_copy,))

    installed = scenarios_loader.read_content("web_desktop")
    assert installed["ui"]["application"]["title"] == "Installed Management"
    assert scenarios_loader.scenario_source_fingerprint("web_desktop") == artifact.ref.digest.removeprefix("sha256:")
    assert scenarios_loader.read_content("web_desktop", space="dev")["ui"]["application"]["title"] == "Management draft"


def test_scenario_root_resolves_manifest_id_through_workspace_registry(
    monkeypatch, tmp_path
) -> None:
    workspace = tmp_path / "workspace"
    scenarios = workspace / "scenarios"
    installed = scenarios / "new_face_vision"
    installed.mkdir(parents=True)
    (installed / "scenario.yaml").write_text(
        "id: new_face_vision_scenario\nversion: 0.2.0\n",
        encoding="utf-8",
    )
    (workspace / "registry.json").write_text(
        json.dumps(
            {
                "version": 1,
                "skills": [],
                "projects": [],
                "scenarios": [
                    {
                        "kind": "scenario",
                        "id": "new_face_vision_scenario",
                        "name": "new_face_vision",
                        "path": "scenarios/new_face_vision",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    paths = SimpleNamespace(
        scenarios_dir=lambda: scenarios,
        dev_scenarios_dir=lambda: tmp_path / "dev" / "scenarios",
    )
    monkeypatch.setattr(
        scenarios_loader, "get_ctx", lambda: SimpleNamespace(paths=paths)
    )

    assert (
        scenarios_loader.scenario_root_for_space(
            "new_face_vision_scenario", "workspace"
        )
        == installed.resolve()
    )
    assert scenarios_loader.scenario_exists(
        "new_face_vision_scenario", space="workspace"
    )


def test_manifest_observes_missing_primary_and_fallback_before_read(monkeypatch, tmp_path):
    primary, fallback = tmp_path / 'primary', tmp_path / 'fallback'
    fallback.mkdir()
    manifest = fallback / 'scenario.yaml'
    manifest.write_text('id: fixture\ntype: desktop\n', encoding='utf-8')
    root_reads, events = [], []

    def roots(*_args):
        root_reads.append(True)
        return primary, fallback

    original = scenarios_loader._read_cached_mapping_file

    def read(**kwargs):
        events.append(('read', kwargs['path']))
        return original(**kwargs)

    monkeypatch.setattr(scenarios_loader, '_candidate_roots', roots)
    monkeypatch.setattr(scenarios_loader, '_read_cached_mapping_file', read)
    result = scenarios_loader.read_manifest('fixture', observe_candidate=lambda path: events.append(('observe', path)))
    assert result['type'] == 'desktop'
    assert root_reads == [True]
    assert events == [('observe', primary / 'scenario.yaml'), ('observe', manifest), ('read', manifest)]


def test_scenario_reads_resolve_repository_fallback_only_when_needed(monkeypatch, tmp_path):
    primary = tmp_path / "workspace" / "scenarios" / "fixture"
    repo = tmp_path / "repo"
    fallback = repo / ".adaos" / "workspace" / "scenarios" / "fixture"
    primary.mkdir(parents=True)
    fallback.mkdir(parents=True)
    (primary / "scenario.yaml").write_text("id: fixture\nname: Installed\n", encoding="utf-8")
    (fallback / "scenario.yaml").write_text("id: fixture\nname: Repository\n", encoding="utf-8")
    fallback_reads = []

    def repo_root():
        fallback_reads.append(repo)
        return repo

    paths = SimpleNamespace(scenarios_dir=lambda: primary.parent, repo_root=repo_root)
    monkeypatch.setattr(scenarios_loader, "get_ctx", lambda: SimpleNamespace(paths=paths))
    assert scenarios_loader.scenario_exists("fixture")
    assert scenarios_loader.read_content("fixture")["name"] == "Installed"
    assert scenarios_loader.read_manifest("fixture")["name"] == "Installed"
    installed = scenarios_loader.scenario_source_fingerprint("fixture")
    assert installed and not fallback_reads

    candidates = []
    assert scenarios_loader.read_manifest("fixture", observe_candidate=candidates.append)["name"] == "Installed"
    assert candidates == [primary / "scenario.yaml", fallback / "scenario.yaml"]
    (primary / "scenario.yaml").unlink()
    repository = scenarios_loader.scenario_source_fingerprint("fixture")
    assert repository and repository != installed
    assert scenarios_loader.read_content("fixture")["name"] == "Repository"


def test_resolve_ui_manifest_materializes_application_and_data_defaults(
    tmp_path,
) -> None:
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {"desktop": {"pageSchema": {"widgets": [{"id": "recipes"}]}}}
        },
        "ydoc_defaults": {"data/recipes/items": [{"id": "one"}]},
    }
    (tmp_path / "webui.json").write_text(json.dumps(webui), encoding="utf-8")

    resolved = _resolve_ui_manifest(
        {"id": "recipes", "ui": {"manifest": "webui.json"}}, scenario_root=tmp_path
    )

    assert resolved["ui"] == webui["ui"]
    assert resolved["data"]["recipes"]["items"] == [{"id": "one"}]
    assert resolved["ydoc_defaults"] == webui["ydoc_defaults"]


def test_scenario_workspace_defaults_use_only_explicit_static_workspace_bindings() -> None:
    def widget(path, scope="workspace", **other):
        return {"dataSource": {"kind": "y", "path": path, "scope": scope, **other}}

    content = {
        "ui": {"application": {"desktop": {"pageSchema": {"widgets": [
            widget("data/recipes/items"),
            widget("data/room_metric/value", "shared"),
            widget("data/state_defaults/ready", "local"),
            widget("data/provider_result", "auto"),
            widget("data/other_provider", nodeId="provider"),
            widget("data/nodes/node-a/skill"),
            widget("data/catalog"),
            widget("ui/application"),
            widget("data/$state.dynamic"),
        ]}}}},
        "data": {"legacy": "not a declaration"},
        "ydoc_defaults": {
            "data/recipes/items": [{"id": "one"}],
            "data/room_metric": {"value": 7, "unbound_sibling": "not imported"},
            "data/state_defaults/ready": None,
            "data/provider_result": {"value": 9},
            "data/other_provider": 11,
            "data/nodes/node-a/skill": {"x": 1},
            "data/catalog": {"apps": []},
            "ui/application": {"x": 1},
            "data/$state.dynamic": 1,
            "data/recipes/../items": [],
            "data/unbound": 2,
        },
    }
    before = json.dumps(content, sort_keys=True)

    assert scenarios_loader.scenario_workspace_ydoc_defaults(content) == {
        "data/recipes/items": [{"id": "one"}],
        "data/room_metric/value": 7,
        "data/state_defaults/ready": None,
    }
    assert json.dumps(content, sort_keys=True) == before


def test_resolve_ui_manifest_rejects_parent_path(tmp_path) -> None:
    outside = tmp_path.parent / "outside-webui.json"
    outside.write_text(
        json.dumps({"ui": {"application": {"desktop": {}}}}), encoding="utf-8"
    )

    content = {"id": "recipes", "ui": {"manifest": "../outside-webui.json"}}

    assert _resolve_ui_manifest(content, scenario_root=tmp_path) == content


def test_read_content_uses_yaml_manifest_without_legacy_scenario_json(
    monkeypatch, tmp_path
) -> None:
    (tmp_path / "scenario.yaml").write_text(
        "id: workflow_lab\nversion: 0.1.0\nui:\n  manifest: webui.json\n",
        encoding="utf-8",
    )
    (tmp_path / "webui.json").write_text(
        json.dumps(
            {
                "schema": "adaos.webui.v1",
                "ui": {
                    "application": {
                        "desktop": {"pageSchema": {"id": "workflow-lab", "widgets": []}}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        scenarios_loader, "_candidate_roots", lambda *_args, **_kwargs: (tmp_path,)
    )
    scenarios_loader.invalidate_cache(scenario_id="workflow_lab", space="workspace")

    content = scenarios_loader.read_content("workflow_lab", space="workspace")

    assert content["id"] == "workflow_lab"
    assert content["ui"]["application"]["desktop"]["pageSchema"]["id"] == "workflow-lab"


def test_yaml_manifest_fingerprint_tracks_adjacent_webui(monkeypatch, tmp_path) -> None:
    (tmp_path / "scenario.yaml").write_text(
        "id: workflow_lab\nversion: 0.1.0\nui:\n  manifest: webui.json\n",
        encoding="utf-8",
    )
    webui_path = tmp_path / "webui.json"
    webui_path.write_text(
        json.dumps({"ui": {"application": {"desktop": {}}}}), encoding="utf-8"
    )
    monkeypatch.setattr(
        scenarios_loader, "_candidate_roots", lambda *_args, **_kwargs: (tmp_path,)
    )

    first = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )
    webui_path.write_text(
        json.dumps(
            {"ui": {"application": {"desktop": {"pageSchema": {"id": "changed"}}}}}
        ),
        encoding="utf-8",
    )
    second = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )

    assert first
    assert second
    assert first != second


def test_scenario_fingerprint_reuses_unchanged_source_bytes(monkeypatch, tmp_path) -> None:
    (tmp_path / "scenario.yaml").write_text(
        "id: workflow_lab\nversion: 0.1.0\nui:\n  manifest: webui.json\n",
        encoding="utf-8",
    )
    (tmp_path / "webui.json").write_text(
        json.dumps({"ui": {"application": {"desktop": {"id": "stable"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        scenarios_loader, "_candidate_roots", lambda *_args, **_kwargs: (tmp_path,)
    )
    scenarios_loader.invalidate_cache(scenario_id="workflow_lab", space="workspace")
    original = scenarios_loader._safe_file_content_fingerprint
    reads: list[str] = []

    def _tracked(path):
        reads.append(path.name)
        return original(path)

    monkeypatch.setattr(scenarios_loader, "_safe_file_content_fingerprint", _tracked)

    first = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )
    reads_after_first = list(reads)
    second = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )

    assert first == second
    assert reads_after_first
    assert reads == reads_after_first


def test_scenario_source_stamp_detects_same_metadata_file_replacement(monkeypatch, tmp_path):
    import os
    from pathlib import Path

    manifest = tmp_path / "scenario.yaml"
    manifest.write_text("id: replaceable\nui:\n  manifest: webui.json\n", encoding="utf8")
    ui = tmp_path / "webui.json"
    ui.write_text('{"ui":{"application":{"desktop":{"id":"before"}}}}', encoding="utf8")
    monkeypatch.setattr(scenarios_loader, "_candidate_roots", lambda *_args, **_kwargs: (tmp_path,))
    scenarios_loader.invalidate_cache(scenario_id="replaceable", space="workspace")
    first = scenarios_loader.scenario_source_fingerprint("replaceable")
    original = ui.stat()
    ui.rename(tmp_path / "old-webui.json")
    ui.write_text('{"ui":{"application":{"desktop":{"id":"after!"}}}}', encoding="utf8")
    os.utime(ui, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert ui.stat().st_size == original.st_size
    assert scenarios_loader.scenario_source_fingerprint("replaceable") != first

    # The manifest path and UI descriptor's parent validation retain their
    # exact safe roots. On a platform with file identity, stat of the
    # already addressed YAML does not repeat realpath.
    if manifest.stat().st_ino:
        resolve = Path.resolve
        def checked(path, *args, **kwargs):
            if path == manifest:
                raise AssertionError("warm addressed source repeated realpath")
            return resolve(path, *args, **kwargs)
        monkeypatch.setattr(Path, "resolve", checked)
        assert scenarios_loader.scenario_source_fingerprint("replaceable")


def test_scenario_fingerprint_is_stable_across_package_relocation(
    monkeypatch, tmp_path
) -> None:
    first_root = tmp_path / "slot-a" / "scenario"
    second_root = tmp_path / "slot-b" / "scenario"
    for root in (first_root, second_root):
        root.mkdir(parents=True)
        (root / "scenario.yaml").write_text(
            "id: workflow_lab\nversion: 0.1.0\nui:\n  manifest: webui.json\n",
            encoding="utf-8",
        )
        (root / "webui.json").write_text(
            json.dumps({"ui": {"application": {"desktop": {"id": "stable"}}}}),
            encoding="utf-8",
        )

    active_root = [first_root]
    monkeypatch.setattr(
        scenarios_loader,
        "_candidate_roots",
        lambda *_args, **_kwargs: tuple(active_root),
    )
    first = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )
    active_root[0] = second_root
    second = scenarios_loader.scenario_source_fingerprint(
        "workflow_lab", space="workspace"
    )

    assert first
    assert first == second
