from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import json

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import builder as builder_api
from adaos.apps.api.auth import require_token
from adaos.services.builder.project_catalog import BuilderProjectCatalogService


@pytest.mark.parametrize("projected", [False, True])
def test_catalog_summaries_use_core_for_project_and_owned_component(
    tmp_path, monkeypatch, projected
):
    from adaos.services.builder.workflow_authority import WorkflowAuthority
    from adaos.services.builder.catalog_file_metadata import file_key

    projects, scenarios, skills = (
        tmp_path / name for name in ("projects", "scenarios", "skills")
    )
    for parent in (projects, scenarios, skills):
        parent.mkdir()
    root, child = projects / "parent", scenarios / "child"
    root.mkdir()
    child.mkdir()
    legacy = {
        "archived": False,
        "updated_at": "2026-01-01T00:00:00Z",
        "builder_llm_model": "legacy",
    }
    authority = WorkflowAuthority(tmp_path / "state")
    for folder, ref in ((root, "project:parent"), (child, "scenario:child")):
        path = folder / "prompt_state.json"
        path.write_text(json.dumps(legacy), encoding="utf-8")
        authority.adopt(ref, path)
        state = authority._read(authority.resolve(ref))
        state.update(
            builder_llm_model="accepted-core",
            updated_at="2026-10-31T06:00:00Z"
            if folder == child
            else legacy["updated_at"],
        )
        authority.write(ref, state)
    manifest = {"id": "parent", "components": {"owned": [{"ref": "scenario:child"}]}}
    monkeypatch.setattr(
        BuilderProjectCatalogService,
        "_project_registry",
        lambda *_, **__: nullcontext([(root, root / "project.yaml", manifest)]),
    )
    monkeypatch.setattr(
        BuilderProjectCatalogService,
        "_projected_file_metadata",
        lambda *_: nullcontext((
            {file_key(root / "prompt_state.json"): legacy}.get if projected else None,
            {},
        )),
    )
    service = BuilderProjectCatalogService(
        skills_root=skills,
        scenarios_root=scenarios,
        projects_root=projects,
        state_dir=tmp_path / "state",
    )
    row = service.list_projects(kind="project")[0]
    assert row["builder_llm_model"] == "accepted-core"
    assert row["updated"] == "2026-10-31T06:00:00Z"
    state = authority.read("project:parent")
    state["archived"] = True
    authority.write("project:parent", state)
    assert service.list_projects(kind="project") == []
    assert (
        service.list_projects(kind="project", include_archived=True)[0]["stage"]
        == "Archive"
    )
    from adaos.services.builder.workflow_authority import WorkflowAuthorityRejected

    path = authority.resolve("project:parent")
    if projected:
        path.write_text("{corrupt", encoding="utf-8")
    else:
        path.unlink()
    with pytest.raises(WorkflowAuthorityRejected):
        service.list_projects(kind="project", include_archived=True)


def test_project_activity_is_a_single_authorized_batch_over_owned_components(
    monkeypatch, tmp_path
):
    import adaos.services.builder.project_catalog as module

    projects, scenarios, skills = (
        tmp_path / name for name in ("projects", "scenarios", "skills")
    )
    for path in (projects, scenarios, skills):
        path.mkdir()
    records = [
        (
            projects / name,
            projects / name / "project.yaml",
            {
                "id": name,
                "components": {
                    "owned": [{"ref": "scenario:shared"}],
                    "dependencies": [{"ref": "skill:must-not-inspect"}],
                },
            },
        )
        for name in ("one", "two")
    ]
    monkeypatch.setattr(
        BuilderProjectCatalogService, "_project_registry", lambda *_, **__: nullcontext(records)
    )
    reads = []

    def summary(root):
        reads.append(root)
        return {"archived": False, "updated_at": "2026-10-27T09:30:00Z" if root == scenarios / "shared" else None,
            "builder_llm_model": None}

    monkeypatch.setattr(module, "_prompt_summary", summary)
    service = BuilderProjectCatalogService(skills_root=skills, scenarios_root=scenarios,
        projects_root=projects, state_dir=tmp_path / "state")
    items = service.list_projects(kind="project")
    assert len(items) == 2
    assert {item["updated"] for item in items} == {"2026-10-27T09:30:00Z"}
    assert reads.count(scenarios / "shared") == 1
    assert not any(path.name == "must-not-inspect" for path in reads)


@pytest.mark.parametrize("kind", ["scenario", "skill"])
def test_catalog_stops_reading_manifests_after_enough_matching_live_rows(tmp_path, monkeypatch, kind):
    import adaos.services.builder.project_catalog as module

    scenarios, skills = tmp_path / "scenarios", tmp_path / "skills"
    scenarios.mkdir()
    skills.mkdir()
    parent = scenarios if kind == "scenario" else skills
    entries = (
        ("a-archived", "Picker archived"), ("b-other", "Another item"),
        ("c-live", "Picker first"), ("d-unused", "Picker next"),
    )
    for name, title in entries:
        source = parent / name
        source.mkdir()
        (source / f"{kind}.yaml").write_text(f"id: {name}\ntitle: {title}\n", encoding="utf-8")
    (parent / "a-archived" / "prompt_state.json").write_text('{"archived": true}', encoding="utf-8")

    reads = []
    read_manifest = module._manifest

    def observe_manifest(path, object_kind):
        reads.append(path.name)
        return read_manifest(path, object_kind)

    monkeypatch.setattr(module, "_manifest", observe_manifest)
    service = BuilderProjectCatalogService(skills, scenarios, tmp_path / "state")
    rows = service.list_projects(kind=kind, query="picker", limit=1, selected_object_type=kind, selected_object_id="c-live")
    assert [(row["id"], row["current"]) for row in rows] == [(f"{kind}:c-live", True)]
    assert reads == ["a-archived", "b-other", "c-live"]


def test_project_catalog_reads_only_manifest_and_prompt_summary(
    monkeypatch, tmp_path: Path
) -> None:
    scenarios = tmp_path / "scenarios"
    skills = tmp_path / "skills"
    scenarios.mkdir()
    skills.mkdir()
    project = scenarios / "shopping"
    project.mkdir()
    (project / "scenario.yaml").write_text(
        "id: shopping\ntitle: Shopping List\ndescription: Groceries\nversion: 0.1.0\n",
        encoding="utf-8",
    )
    (project / "prompt_state.json").write_text(
        '{"archived": false, "updated_at": "2026-07-21T10:00:00Z", "base_tz": "large"}',
        encoding="utf-8",
    )
    tz = project / "tz"
    tz.mkdir()
    (tz / "base_tz.md").write_text("x" * 100_000, encoding="utf-8")
    (skills / "test_skill").mkdir()
    (skills / "test_skill" / "skill.yaml").write_text(
        "name: test_skill\nversion: 1.0.0\n", encoding="utf-8"
    )

    reads: list[Path] = []
    original_read_text = Path.read_text

    def _read_text(path: Path, *args, **kwargs):
        reads.append(path)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)
    binding = tmp_path / "state" / "builder" / "workbench" / "bindings"
    binding.mkdir(parents=True)
    (binding / "dev1.json").write_text(
        '{"preview_webspace_id": "preview-one"}', encoding="utf-8"
    )
    service = BuilderProjectCatalogService(
        skills_root=skills,
        scenarios_root=scenarios,
        state_dir=tmp_path / "state",
    )

    items = service.list_projects(
        selected_object_type="scenario",
        selected_object_id="shopping",
        webspace_id="dev1",
    )

    assert [item["id"] for item in items] == ["scenario:shopping", "skill:test_skill"]
    assert items[0]["current"] is True
    assert items[0]["space"] == "preview-one"
    assert items[0]["updated"] == "2026-07-21T10:00:00Z"
    assert sum(path.name == "dev1.json" for path in reads) == 1
    assert sum(path.name == "scenario.yaml" for path in reads) == 1
    assert sum(path.name == "prompt_state.json" for path in reads) == 1
    assert not any(path.name == "base_tz.md" for path in reads)


def test_catalog_summary_cache_tracks_source_changes_and_does_not_share_mutable_models(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    path = tmp_path / "prompt_state.json"
    atomic_write_json(path, {"archived": False, "builder_llm_model": {"model": "original"}})
    reads = []
    original = Path.read_text

    def read(target, *args, **kwargs):
        if target == path:
            reads.append(target)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    first = module._prompt_summary(tmp_path)
    first["builder_llm_model"]["model"] = "tampered"
    assert module._prompt_summary(tmp_path)["builder_llm_model"] == {"model": "original"}
    assert len(reads) == 1
    atomic_write_json(path, {"archived": True})
    assert module._prompt_summary(tmp_path)["archived"] is True
    assert len(reads) == 2


def test_catalog_prompt_summary_checks_one_file_instance_and_retries_unreadable_source(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import adaos.services.builder.project_catalog as module
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    path = tmp_path / "prompt_state.json"
    atomic_write_json(path, {"builder_llm_model": "first"})
    first = path.stat()
    real_stat, real_read = Path.stat, Path.read_text
    observations = []
    temporarily_unreadable = False

    def stat_file(target, *args, **kwargs):
        value = real_stat(target, *args, **kwargs)
        if target != path:
            return value
        observations.append(value.st_ino)
        return SimpleNamespace(st_dev=value.st_dev, st_ino=value.st_ino, st_size=value.st_size, st_mode=value.st_mode,
                               st_mtime_ns=first.st_mtime_ns, st_ctime_ns=first.st_ctime_ns)

    def read_file(target, *args, **kwargs):
        if target == path and temporarily_unreadable:
            raise PermissionError("fixture file is briefly unavailable")
        return real_read(target, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_file)
    monkeypatch.setattr(Path, "read_text", read_file)
    assert module._prompt_summary(tmp_path)["builder_llm_model"] == "first"
    assert len(observations) == 1

    atomic_write_json(path, {"builder_llm_model": "other"})
    assert real_stat(path).st_ino != first.st_ino
    temporarily_unreadable = True
    assert module._prompt_summary(tmp_path)["builder_llm_model"] is None
    temporarily_unreadable = False
    assert module._prompt_summary(tmp_path)["builder_llm_model"] == "other"


def test_project_catalog_api_forwards_bounded_query() -> None:
    from threading import get_ident

    calls: list[dict] = []
    catalog_threads: list[int] = []
    request_threads: list[int] = []

    async def authorize():
        request_threads.append(get_ident())

    class _Catalog:
        def list_projects(self, **kwargs):
            calls.append(kwargs)
            catalog_threads.append(get_ident())
            return [{"id": "scenario:shopping", "title": "Shopping List"}]

    app = FastAPI()
    app.include_router(builder_api.router, prefix="/api/builder")
    app.dependency_overrides[require_token] = authorize
    app.dependency_overrides[builder_api._get_project_catalog_service] = _Catalog
    client = TestClient(app)

    response = client.get(
        "/api/builder/workbench/projects",
        params={
            "kind": "scenario",
            "query": "shop",
            "limit": 20,
            "selected_object_type": "scenario",
            "selected_object_id": "shopping",
            "webspace_id": "dev1",
        },
    )

    assert response.status_code == 200
    assert response.json() == [{"id": "scenario:shopping", "title": "Shopping List"}]
    assert len(request_threads) == len(catalog_threads) == 1
    assert catalog_threads != request_threads
    assert calls == [
        {
            "kind": "scenario",
            "query": "shop",
            "limit": 20,
            "selected_object_type": "scenario",
            "selected_object_id": "shopping",
            "webspace_id": "dev1",
            "include_archived": False,
        }
    ]


def test_project_catalog_sdk_facade_delegates(monkeypatch) -> None:
    from adaos.sdk.builder import project_catalog

    calls: list[dict] = []

    class _Catalog:
        def list_projects(self, **kwargs):
            calls.append(kwargs)
            return [{"id": "project:demo", "title": "Demo"}]

    monkeypatch.setattr(
        BuilderProjectCatalogService,
        "from_context",
        classmethod(lambda cls: _Catalog()),
    )

    assert project_catalog.list_projects(kind="project", limit=5) == [
        {"id": "project:demo", "title": "Demo"}
    ]
    assert calls == [{"kind": "project", "limit": 5}]


def test_project_catalog_api_exposes_a_retryable_preparation_condition():
    from adaos.services.application_registry_projection import DevelopmentCatalogPreparing

    class _Catalog:
        def list_projects(self, **kwargs):
            raise DevelopmentCatalogPreparing("Concurrent source change")

    app = FastAPI()
    app.include_router(builder_api.router, prefix="/api/builder")
    app.dependency_overrides[require_token] = lambda: None
    app.dependency_overrides[builder_api._get_project_catalog_service] = _Catalog
    result = TestClient(app).get("/api/builder/workbench/projects")
    assert result.status_code == 409
    assert result.json() == {"detail": {"code": "development_catalog_preparing", "retryable": True}}


def test_project_catalog_includes_composition_projects(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    root = projects / "root_mgmnt"
    root.mkdir()
    (root / "project.yaml").write_text(
        "\n".join(
            [
                "schema: adaos.project.v1",
                "kind: project",
                "id: root_mgmnt",
                "version: 0.1.0",
                "profiles:",
                "  - adaos.root_mgmnt.operator.v1",
                "components:",
                "  owned:",
                "    - ref: scenario:root_mgmnt_ops",
                "      role: primary",
                "    - ref: skill:root_mgmnt",
                "      role: implementation",
                "  dependencies: []",
                "entrypoints:",
                "  - id: ops",
                "    presentation: scenario:root_mgmnt_ops",
                "    default: true",
                "    bindings: {}",
                "catalog:",
                "  title: Root Management",
                "  title_i18n:",
                "    en: Root Management",
                "    ru: \u0423\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u0435 Root",
                "  description: Private operator plane",
                "  description_i18n:",
                "    en: Private operator plane",
                "    ru: \u0417\u0430\u043a\u0440\u044b\u0442\u044b\u0439 \u043e\u043f\u0435\u0440\u0430\u0442\u043e\u0440\u0441\u043a\u0438\u0439 \u043a\u043e\u043d\u0442\u0443\u0440",
                "  categories: [ops]",
                "  tags: [root]",
                "publication:",
                "  stage: alpha",
                "  visibility: unlisted",
                "  channel: stable",
                "install:",
                "  default: false",
                "  features: []",
                "lifecycle:",
                "  uninstall:",
                "    components: retain",
                "    runtime_data: retain",
                "    source_artifacts: retain",
                "",
            ]
        ),
        encoding="utf-8",
    )
    service = BuilderProjectCatalogService(
        skills_root=tmp_path / "skills",
        scenarios_root=tmp_path / "scenarios",
        state_dir=tmp_path / "state",
        projects_root=projects,
    )

    items = service.list_projects(
        kind="project",
        selected_object_type="project",
        selected_object_id="root_mgmnt",
    )

    assert len(items) == 1
    item = items[0]
    assert item["id"] == "project:root_mgmnt"
    assert item["title"] == "Root Management"
    assert item["title_i18n"] == {
        "en": "Root Management",
        "ru": "\u0423\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u0435 Root",
    }
    assert item["description"] == "Private operator plane"
    assert item["description_i18n"] == {
        "en": "Private operator plane",
        "ru": "\u0417\u0430\u043a\u0440\u044b\u0442\u044b\u0439 \u043e\u043f\u0435\u0440\u0430\u0442\u043e\u0440\u0441\u043a\u0438\u0439 \u043a\u043e\u043d\u0442\u0443\u0440",
    }
    assert item["subtitle_i18n"] == item["description_i18n"]
    assert item["type"] == "Project"
    assert item["type_i18n"] == {"key": "builder.project_type.project"}
    assert item["primary_ref"] == "scenario:root_mgmnt_ops"
    assert item["component_refs"] == ["scenario:root_mgmnt_ops", "skill:root_mgmnt"]
    assert item["entrypoints"][0]["id"] == "ops"
    assert item["current"] is True


def test_project_catalog_reuses_registry_projection_for_project_queries(
    tmp_path: Path, monkeypatch
) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    projects = tmp_path / "projects"
    root = projects / "fast_search"
    root.mkdir(parents=True)
    (root / "project.yaml").write_text(
        "\n".join(
            [
                "schema: adaos.project.v1",
                "kind: project",
                "id: fast_search",
                "version: 0.1.0",
                "profiles: []",
                "components:",
                "  owned:",
                "    - ref: scenario:fast_search",
                "      role: primary",
                "  dependencies: []",
                "entrypoints:",
                "  - id: main",
                "    presentation: scenario:fast_search",
                "    default: true",
                "    bindings: {}",
                "catalog:",
                "  title: Fast Search",
                "  description: Indexed Project",
                "  categories: []",
                "  tags: []",
                "publication:",
                "  stage: alpha",
                "  visibility: unlisted",
                "  channel: stable",
                "install:",
                "  default: false",
                "  features: []",
                "lifecycle:",
                "  uninstall:",
                "    components: retain",
                "    runtime_data: retain",
                "    source_artifacts: retain",
                "",
            ]
        ),
        encoding="utf-8",
    )
    service = BuilderProjectCatalogService(
        skills_root=tmp_path / "skills",
        scenarios_root=tmp_path / "scenarios",
        state_dir=tmp_path / "state",
        projects_root=projects,
    )
    assert (
        service.list_projects(kind="project", query="Fast")[0]["object_id"]
        == "fast_search"
    )

    def fail_project_manifest_read(path: Path, *args, **kwargs):
        if path.name == "project.yaml":
            raise AssertionError("project catalog reparsed project.yaml")
        return original_read_text(path, *args, **kwargs)

    original_read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", fail_project_manifest_read)

    def fail_projection_setup(*_):
        raise AssertionError("prepared Builder catalog entered registry schema management")

    monkeypatch.setattr(ApplicationRegistryProjection, "_connect", fail_projection_setup)
    assert (
        service.list_projects(kind="project", query="Indexed")[0]["object_id"]
        == "fast_search"
    )


def test_project_picker_reads_only_matching_rows_until_the_visible_limit(tmp_path, monkeypatch):
    import os

    from adaos.sdk.developer import compositions
    from adaos.services import application_registry_projection as apreg

    projects = tmp_path / "projects"
    service = BuilderProjectCatalogService(tmp_path / "skills", tmp_path / "scenarios", tmp_path / "state", projects)
    fixture = [
        ("later", "Picker", "Straße обзор"),
        ("first", " Picker ", " Straße обзор "),
        ("other_match", "Other title", "Straße обзор"),
        ("archived", "Picker", "Straße обзор"),
        *((f"unrelated_{index}", "Unrelated project", "Other description") for index in range(32)),
    ]
    for rank, (project_id, title, description) in enumerate(fixture):
        root = projects / project_id
        root.mkdir(parents=True)
        project = compositions._new_project_definition(
            project_id, primary_ref=f"scenario:{project_id}", title=title, description=description,
        )
        project["catalog"].update(title=title, description=description)
        manifest = root / "project.yaml"
        manifest.write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
        stamp = 1_800_000_000_000_000_000 + rank * 1_000_000_000
        os.utime(manifest, ns=(stamp, stamp))
    (projects / "archived" / "prompt_state.json").write_text('{"archived":true}', encoding="utf-8")

    registry = apreg.ApplicationRegistryProjection(service.state_dir)
    registry.rebuild_development_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
    )
    decoded = []
    load = apreg._load_json

    def observe_decode(value, default):
        result = load(value, default)
        if isinstance(result, dict) and result.get("source_kind") == apreg.DEVELOPMENT_PROJECT_SOURCE_KIND:
            decoded.append(result["id"])
        return result

    monkeypatch.setattr(apreg, "_load_json", observe_decode)
    result = service.list_projects(
        kind="project", query="PICKER STRASSE ОБЗОР", limit=1, selected_object_type="project", selected_object_id="first",
    )
    assert [row["object_id"] for row in result] == ["first"]
    assert result[0]["current"] is True
    assert result[0]["title"] == "Picker"
    assert result[0]["description"] == "Straße обзор"
    assert decoded == ["archived", "other_match", "first"]


def test_project_catalog_hides_archived_projects_unless_requested(
    tmp_path: Path,
) -> None:
    scenarios = tmp_path / "scenarios"
    project = scenarios / "archived_scene"
    project.mkdir(parents=True)
    (project / "scenario.yaml").write_text(
        "id: archived_scene\ntitle: Archived scene\ndescription: Old work\nversion: 1.0.0\n",
        encoding="utf-8",
    )
    (project / "prompt_state.json").write_text('{"archived": true}', encoding="utf-8")
    service = BuilderProjectCatalogService(
        skills_root=tmp_path / "skills",
        scenarios_root=scenarios,
        state_dir=tmp_path / "state",
    )

    assert service.list_projects() == []
    assert [item["id"] for item in service.list_projects(include_archived=True)] == [
        "scenario:archived_scene"
    ]


def test_project_catalog_stops_after_yaml_catalog_header(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    project = skills / "large_skill"
    project.mkdir(parents=True)
    nested_tools = "\n".join(
        f"  - name: tool_{index}\n    description: Tool {index}\n    input_schema:\n      type: object"
        for index in range(500)
    )
    (project / "skill.yaml").write_text(
        "name: large_skill\n"
        "version: 1.2.3\n"
        "description: Large development skill.\n"
        "title_i18n:\n"
        "  key: skill.large.title\n"
        "  fallback: Large Skill\n"
        "depends:\n"
        "  - shared_skill\n"
        "tools:\n"
        f"{nested_tools}\n",
        encoding="utf-8",
    )
    service = BuilderProjectCatalogService(
        skills_root=skills,
        scenarios_root=tmp_path / "scenarios",
        state_dir=tmp_path / "state",
    )

    items = service.list_projects(kind="skill")

    assert len(items) == 1
    assert items[0]["object_id"] == "large_skill"
    assert items[0]["depends"] == ["shared_skill"]

    (project / "skill.yaml").write_text(
        "name: large_skill\nversion: 2.0.0\ndescription: Updated development skill.\n",
        encoding="utf-8",
    )

    refreshed = service.list_projects(kind="skill")

    assert refreshed[0]["version"] == "2.0.0"
    assert refreshed[0]["description"] == "Updated development skill."
