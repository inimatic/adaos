from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from contextlib import closing

import pytest
import yaml

from adaos.sdk.developer import compositions
from adaos.services.application_registry_projection import ApplicationRegistryProjection


def test_operation_summaries_reuse_an_exact_revision_and_detach_nested_values(tmp_path):
    from adaos.services.applications.read_cache import stat_bound_projection

    source, cache = tmp_path / "operation", tmp_path / "summary"
    source.write_text("first", encoding="utf-8")
    def project():
        return {"nested": {"value": source.read_text(encoding="utf-8")}}
    assert stat_bound_projection(source, cache, project)["nested"]["value"] == "first"
    cached = stat_bound_projection(source, cache, project)
    cached["nested"]["value"] = "modified by caller"
    cache.unlink()
    assert stat_bound_projection(source, cache, lambda: pytest.fail("read unchanged source")) == project()
    replacement = tmp_path / "next"
    replacement.write_text("second", encoding="utf-8")
    replacement.replace(source)
    assert stat_bound_projection(source, cache, project)["nested"]["value"] == "second"


_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64


def test_projection_reads_do_not_commit_fts_metadata(tmp_path):
    projection = ApplicationRegistryProjection(tmp_path)
    with closing(projection._connect()) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()[0]
        assert projection.list_workspace_projects() == []
        assert projection.list_workspace_projects() == []
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before


def test_projection_read_does_not_wait_for_an_existing_writer(tmp_path):
    projection = ApplicationRegistryProjection(tmp_path)
    with closing(projection._connect()) as writer:
        if not projection._get_meta(writer, "fts5_available"):
            pytest.skip("SQLite runtime has no FTS5")
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert projection.list_workspace_projects() == []
        finally:
            writer.rollback()


def test_interrupted_initial_schema_preparation_leaves_no_partial_registry(tmp_path, monkeypatch):
    from adaos.services.applications import registry_navigation

    projection = ApplicationRegistryProjection(tmp_path)
    prepare_navigation = registry_navigation.ensure_navigation_schema

    def interrupt(con):
        prepare_navigation(con)
        raise OSError("fixture interrupted schema preparation")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(registry_navigation, "ensure_navigation_schema", interrupt)
        with pytest.raises(OSError, match="interrupted schema preparation"):
            projection._connect()

    with closing(sqlite3.connect(projection.db_path)) as con:
        assert con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []

    with closing(projection._connect()) as con:
        assert registry_navigation.navigation_schema_current(con)
        assert con.execute("SELECT COUNT(*) FROM application_index").fetchone()[0] == 0


def test_legacy_skill_interface_header_is_migrated_and_reprepared(tmp_path):
    from adaos.services.applications.registry_navigation import navigation_schema_current
    from adaos.services.applications.release_tool_interfaces import SKILL_PACKAGE_INTERFACE_SCHEMA

    registry = ApplicationRegistryProjection(tmp_path)
    with closing(registry._connect()) as con, con:
        con.execute("ALTER TABLE application_skill_package_interface DROP COLUMN package_version")
        con.execute(
            """INSERT INTO application_skill_package_interface
               (package_digest,interface_schema,component_ref,package_manifest_digest,interface_digest)
               VALUES (?,?,?,?,?)""",
            (_DIGEST_A, SKILL_PACKAGE_INTERFACE_SCHEMA, "skill:example", _DIGEST_B, _DIGEST_C),
        )
        assert not navigation_schema_current(con)

    with closing(registry._connect()) as con:
        assert navigation_schema_current(con)
        assert con.execute("SELECT package_version FROM application_skill_package_interface").fetchone()[0] == ""
    assert registry.navigation.prepared_skill_package_digests((_DIGEST_A,)) == frozenset()


class _StoreRecord:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def to_dict(self) -> dict:
        return dict(self._payload)


def _permission_profile() -> dict:
    return {
        "schema": "adaos.application.permission_profile.v1",
        "required": [
            {"id": "workspace.read", "purpose": "Read application data"},
            {"id": "workspace.write", "purpose": "Persist application data"},
        ],
        "optional": [
            {
                "id": "notifications.send",
                "purpose": "Notify assigned users",
                "approval_policy": "ask_in_context",
            }
        ],
        "data_practices": {
            "collected": ["user_content"],
            "sent_off_device": ["project_metadata"],
        },
        "notifications": [{"id": "assignment_updates"}],
    }


def _application_roles() -> list[dict]:
    return [
        {
            "id": "viewer",
            "title": "Viewer",
            "grants": ["app.view"],
            "assignable_to": ["owner", "member", "child", "guest"],
            "default_for": {"guest": "viewer"},
            "requires_permissions": ["workspace.read"],
        },
        {
            "id": "editor",
            "title": "Editor",
            "grants": ["app.view", "app.write"],
            "assignable_to": ["owner", "member"],
            "default_for": {},
            "requires_permissions": ["workspace.write"],
        },
    ]


class _FakeApplicationStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def list_applications(self) -> tuple[_StoreRecord, ...]:
        return (
            _StoreRecord(
                {
                    "schema": "adaos.application.v1",
                    "application_id": "app_demo",
                    "legacy_project_id": "demo",
                    "publisher_ref": "subnet:local",
                    "slug": "app_demo",
                    "display": {"title": "Demo App", "summary": "Installed demo"},
                    "visibility": "public",
                    "entrypoints": [
                        {"entrypoint_id": "main", "presentation_ref": "skill:demo"}
                    ],
                    "publisher": {"publisher_ref": "subnet:local"},
                    "protection": {},
                    "lifecycle": "active",
                    "revision": 1,
                }
            ),
        )

    def list_installations(self) -> tuple[_StoreRecord, ...]:
        return (
            _StoreRecord(
                {
                    "schema": "adaos.application.installation.v1",
                    "installation_id": "installation:demo",
                    "application_id": "app_demo",
                    "installed_release_digest": _DIGEST_A,
                    "component_refs": [
                        {
                            "component_ref": "skill:demo",
                            "package_digest": _DIGEST_C,
                            "lifecycle": "bound",
                        }
                    ],
                    "data_policy": "retain",
                    "status": "active",
                    "revision": 1,
                }
            ),
        )

    def list_runtime_selections(self) -> tuple[_StoreRecord, ...]:
        return (
            _StoreRecord(
                {
                    "schema": "adaos.application.runtime_selection.v1",
                    "webspace_id": "workspace",
                    "application_id": "app_demo",
                    "source": "local_trial",
                    "release_digest": _DIGEST_B,
                    "runtime_root_ref": "trial:demo",
                    "revision": 1,
                }
            ),
        )

    def get_channels(self, application_id: str) -> dict:
        assert application_id == "app_demo"
        return {
            "schema": "adaos.application.channel_set.v1",
            "application_id": application_id,
            "revision": 1,
            "channels": {"stable": _DIGEST_A, "prerelease": _DIGEST_B},
        }

    def list_releases(self, application_id: str) -> tuple[_StoreRecord, ...]:
        assert application_id == "app_demo"
        return (
            _StoreRecord(
                {
                    "schema": "adaos.application.release.v1",
                    "application_id": application_id,
                    "publisher_ref": "subnet:local",
                    "legacy_project_id": "demo",
                    "version": "1.0.0",
                    "release_digest": _DIGEST_A,
                    "project_release": {
                        "schema": "adaos.artifact.project_release.v1",
                        "project_id": "demo",
                        "version": "1.0.0",
                        "permissions": ["workspace.read", "workspace.write"],
                    },
                    "permission_profile": _permission_profile(),
                    "application_roles": _application_roles(),
                    "lifecycle": "stable",
                }
            ),
        )


def _project(project_id: str, component_ref: str = "scenario:demo") -> dict:
    return {
        "schema": "adaos.project.v1",
        "kind": "project",
        "id": project_id,
        "version": "0.1.0",
        "profiles": ["adaos.demo.v1"],
        "components": {
            "owned": [{"ref": component_ref, "role": "primary"}],
            "dependencies": [],
        },
        "entrypoints": [
            {
                "id": "main",
                "presentation": component_ref,
                "default": True,
                "bindings": {},
            }
        ],
        "catalog": {
            "title": f"{project_id} title",
            "description": "Projection smoke",
            "categories": ["demo"],
            "tags": ["registry"],
        },
        "publication": {"stage": "alpha", "visibility": "unlisted", "channel": "stable"},
        "install": {"default": False, "features": []},
        "lifecycle": {
            "uninstall": {
                "components": "retain",
                "runtime_data": "retain",
                "source_artifacts": "retain",
            }
        },
    }


def _write_project(root: Path, value: dict) -> None:
    project_root = root / value["id"]
    project_root.mkdir(parents=True, exist_ok=True)
    (project_root / "project.yaml").write_text(
        yaml.safe_dump(value, sort_keys=False),
        encoding="utf-8",
    )


def _rebuild(service: ApplicationRegistryProjection, projects_root: Path) -> dict:
    return service.rebuild_development_projects(
        projects_root,
        parser=compositions._parse_project,
        schema_bytes=compositions._schema_path().read_bytes(),
    )


def test_development_catalog_candidate_batches_keep_one_projection_snapshot(tmp_path):
    projects = tmp_path / "projects"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    for project_id in ("one", "two"):
        _write_project(projects, _project(project_id, f"scenario:{project_id}"))
    _rebuild(projection, projects)
    first, second = projection.list_development_projects()

    with closing(projection.iter_development_catalog_candidates(query="", batch_size=1)) as pages:
        assert next(pages) == first
        projection.remove_development_project(second["id"])
        assert list(pages) == [second]

    with closing(projection.iter_development_catalog_candidates(query="", batch_size=1)) as pages:
        assert list(pages) == [first]


def test_development_rebuild_preserves_addressed_mutations_committed_during_scan(tmp_path):
    from adaos.services.development_source_admission import source_write_admission

    projects = tmp_path / "projects"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    schema = compositions._schema_path().read_bytes()
    for project_id in ("edit", "remove"):
        _write_project(projects, _project(project_id, f"scenario:{project_id}"))
    _rebuild(projection, projects)
    committed = []

    def mutate(progress):
        if progress["scanned"] != 2:
            return
        with source_write_admission(projects):
            corrected = _project("edit", "scenario:edit")
            corrected["catalog"]["title"] = "Current owner title"
            _write_project(projects, corrected)
            _write_project(projects, _project("insert", "scenario:insert"))
            for project_id in ("edit", "insert"):
                projection.refresh_development_manifest(
                    projects / project_id / "project.yaml", parser=compositions._parse_project, schema_bytes=schema,
                )
            (projects / "remove" / "project.yaml").unlink()
            projection.remove_development_project("remove")
        committed.extend(projection.list_development_projects())

    interrupted = projection.rebuild_development_projects(
        projects, parser=compositions._parse_project, schema_bytes=schema, allow_reuse=False, progress=mutate,
    )
    assert {row["id"] for row in committed} == {"edit", "insert"}
    assert projection.list_development_projects() == committed
    assert interrupted["status"] == "superseded"
    assert next(row for row in committed if row["id"] == "edit")["title"] == "Current owner title"
    assert _rebuild(projection, projects)["status"] == "completed"
    assert projection.list_development_projects() == committed


def test_first_development_rebuild_cannot_recreate_a_removed_unindexed_project(tmp_path):
    from adaos.services.development_source_admission import source_write_admission

    projects = tmp_path / "projects"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    _write_project(projects, _project("gone"))

    def remove(_):
        with source_write_admission(projects):
            (projects / "gone" / "project.yaml").unlink()
            projection.remove_development_project("gone")

    result = projection.rebuild_development_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
        allow_reuse=False, progress=remove,
    )
    assert projection.list_development_projects() == []
    assert result["status"] == "superseded"


def test_workspace_projection_commit_does_not_supersede_a_development_rebuild(tmp_path):
    development, workspace = tmp_path / "development", tmp_path / "workspace"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    schema = compositions._schema_path().read_bytes()
    _write_project(development, _project("dev", "scenario:dev"))
    _write_project(workspace, _project("ordinary", "scenario:ordinary"))

    def observe_workspace(_):
        result = projection.rebuild_workspace_projects(workspace, parser=compositions._parse_project, schema_bytes=schema)
        assert result["status"] == "completed"

    result = projection.rebuild_development_projects(
        development, parser=compositions._parse_project, schema_bytes=schema, progress=observe_workspace,
    )
    assert result["status"] == "completed"
    assert [row["id"] for row in projection.list_development_projects()] == ["dev"]
    assert [row["id"] for row in projection.list_workspace_projects()] == ["ordinary"]


def test_addressed_workspace_recovery_wins_over_an_earlier_bulk_observation(tmp_path):
    from adaos.services.application_registry_projection import ApplicationRegistryProjectionError
    from adaos.services.project_install import _parse_workspace_project

    workspace = tmp_path / "workspace" / "projects"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    schema = compositions._schema_path().read_bytes()
    original = _project("ordinary", "scenario:ordinary")
    _write_project(workspace, original)
    manifest = workspace / "ordinary" / "project.yaml"
    corrected = {**original, "catalog": {**original["catalog"], "title": "Current Project title"}}

    def observe_workspace(_):
        _write_project(workspace, corrected)
        projection.refresh_workspace_manifest(manifest, parser=_parse_workspace_project, schema_bytes=schema)

    result = projection.rebuild_workspace_projects(workspace, parser=_parse_workspace_project,
                                                   schema_bytes=schema, progress=observe_workspace)
    assert result["status"] == "superseded"
    assert projection.workspace_projects_by_ids(("ordinary",))[0]["title"] == "Current Project title"

    def parse_then_replace(raw, actual_schema):
        parsed = _parse_workspace_project(raw, actual_schema)
        _write_project(workspace, original)
        return parsed

    with pytest.raises(ApplicationRegistryProjectionError, match="Project source changed during validation"):
        projection.refresh_workspace_manifest(manifest, parser=parse_then_replace, schema_bytes=schema)
    assert projection.workspace_projects_by_ids(("ordinary",))[0]["title"] == "Current Project title"


def test_cold_catalog_consumers_share_one_native_preparation(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from adaos.services import application_registry_projection as apreg

    projects = tmp_path / "projects"
    projection = ApplicationRegistryProjection(tmp_path / "state")
    _write_project(projects, _project("shared"))
    schema = compositions._schema_path().read_bytes()
    parsing, joining, release = Event(), Event(), Event()
    calls = []
    lock_attempts = []
    native_lock = apreg.mutation_lock

    @contextmanager
    def observe_lock(path, **kwargs):
        if path.name == ".development-catalog-preparation.lock":
            lock_attempts.append(path)
            if len(lock_attempts) == 2:
                joining.set()
        with native_lock(path, **kwargs):
            yield

    def parse(raw, actual_schema):
        calls.append(raw)
        parsing.set()
        assert release.wait(5)
        return compositions._parse_project(raw, actual_schema)

    def read_catalog():
        projection.prepare_development_catalog(
            projects, parser=parse, read_schema=lambda: schema, require_trusted_runtime_start=True,
        )
        return projection.list_development_projects()

    monkeypatch.setattr(apreg, "mutation_lock", observe_lock)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(read_catalog)
        try:
            assert parsing.wait(5)
            second = workers.submit(read_catalog)
            assert joining.wait(5)
        finally:
            release.set()
        first_result = first.result(timeout=10)
        assert first_result == second.result(timeout=10)
    assert [row["id"] for row in first_result] == ["shared"]
    assert len(calls) == 1


def test_registry_startup_creates_source_index_on_new_and_existing_databases(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("cached", "scenario:cached"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    service.start_epoch(runtime_instance_id="clean-install")
    _rebuild(service, projects)

    with closing(sqlite3.connect(service.db_path)) as con:
        columns = con.execute("SELECT name FROM pragma_index_info('application_index_source')").fetchall()
        existing = con.execute("SELECT rowid, source_id, payload_digest FROM application_index").fetchall()
        assert columns == [("source_kind",), ("source_id",)]
        assert len(existing) == 1
        con.execute("DROP INDEX application_index_source")

    service.start_epoch(runtime_instance_id="after-upgrade")

    with closing(sqlite3.connect(service.db_path)) as con:
        assert con.execute("SELECT name FROM pragma_index_info('application_index_source')").fetchall() == columns
        assert con.execute("SELECT rowid, source_id, payload_digest FROM application_index").fetchall() == existing


def test_registry_projection_rebuilds_dev_projects_and_queries_without_manifest_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("alpha", "scenario:alpha"))
    _write_project(projects, _project("beta", "scenario:beta"))
    (projects / "beta" / "README.md").write_text(
        "# Beta\n\nOperator setup guide.\n", encoding="utf-8"
    )
    service = ApplicationRegistryProjection(tmp_path / "state")

    result = _rebuild(service, projects)

    assert result["status"] == "completed"
    assert result["scanned"] == 2
    assert result["indexed"] == 2
    assert result["source_watermark"].startswith("sha256:")
    assert service.db_path == tmp_path / "state" / "applications" / "registry.sqlite3"

    def explode(*_args, **_kwargs):
        raise AssertionError("hot query reparsed project.yaml")

    monkeypatch.setattr(compositions, "_parse_project", explode)

    listed = service.list_development_projects(query="beta title")
    owners = service.project_for_component("scenario:alpha")

    assert [item["id"] for item in listed] == ["beta"]
    assert listed[0]["readme"] == "# Beta\n\nOperator setup guide.\n"
    listed[0]["components"]["owned"].clear()
    assert service.list_development_projects(query="beta title")[0]["components"]["owned"]
    assert owners[0]["id"] == "alpha"
    assert owners[0]["primary_ref"] == "scenario:alpha"


def test_registry_projection_indexes_development_permission_profiles_and_roles(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    project = _project("alpha", "scenario:alpha")
    project["permission_profile"] = _permission_profile()
    project["application_roles"] = _application_roles()
    _write_project(projects, project)
    service = ApplicationRegistryProjection(tmp_path / "state")

    _rebuild(service, projects)

    profiles = service.application_permission_profiles("alpha", source_kind="dev_project")
    roles = service.application_roles("alpha", source_kind="dev_project")

    assert profiles[0]["flat_permissions"] == [
        "notifications.send",
        "workspace.read",
        "workspace.write",
    ]
    assert profiles[0]["permission_profile_digest"].startswith("sha256:")
    assert profiles[0]["declaration_summary"]["privacy_labels"]["sent_off_device"] is True
    assert [item["role_id"] for item in roles] == ["editor", "viewer"]
    assert roles[0]["capabilities"] == ["app.view", "app.write"]


def test_registry_projection_isolates_invalid_permission_profile_from_catalog_rebuild(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    valid = _project("valid", "scenario:valid")
    valid["permission_profile"] = _permission_profile()
    broken = _project("broken_profile", "scenario:broken_profile")
    broken["permission_profile"] = _permission_profile()
    broken["permission_profile"]["data_practices"]["collected"] = [
        "private phone and email"
    ]
    broken["application_roles"] = _application_roles()
    _write_project(projects, valid)
    _write_project(projects, broken)
    service = ApplicationRegistryProjection(tmp_path / "state")

    result = _rebuild(service, projects)

    assert result["status"] == "completed"
    assert {item["id"] for item in service.list_development_projects()} == {
        "broken_profile",
        "valid",
    }
    profile = service.application_permission_profiles(
        "broken_profile", source_kind="dev_project"
    )[0]
    assert profile["validation_status"] == "invalid"
    assert profile["permission_profile_digest"] is None
    assert profile["declaration_summary"]["repair_required"] is True
    assert "canonical identifier" in profile["declaration_summary"]["error"]
    assert service.application_roles("broken_profile", source_kind="dev_project") == []


def test_registry_projection_rebuild_reuses_unchanged_sources_without_manifest_parse(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("cached", "scenario:cached"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)

    def explode(*_args, **_kwargs):
        raise AssertionError("unchanged project.yaml should not be parsed")

    result = service.rebuild_development_projects(
        projects,
        parser=explode,
        schema_bytes=compositions._schema_path().read_bytes(),
    )

    assert result["status"] == "completed"
    assert result["scanned"] == 1
    assert result["indexed"] == 1
    assert result["reused"] == 1
    assert result["changed"] == 0
    assert result["manifest_parse_validation_calls"] == 0
    assert result["timings_ms"]["manifest_parse_validation"] == 0
    assert service.project_for_component("scenario:cached")[0]["id"] == "cached"


def test_registry_projection_revalidates_only_the_changed_manifest(tmp_path: Path, monkeypatch) -> None:
    projects = tmp_path / "projects"
    project_ids = [f"project-{index:02d}" for index in range(12)]
    for project_id in project_ids:
        _write_project(projects, _project(project_id, f"scenario:{project_id}"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)

    changed_id = project_ids[6]
    _write_project(projects, _project(changed_id, "scenario:changed"))
    parsed: list[bytes] = []
    resolved: list[str] = []
    resolve = Path.resolve

    def observe_parser(raw: bytes, schema: bytes) -> dict:
        parsed.append(raw)
        return compositions._parse_project(raw, schema)

    def observe_resolution(path, *args, **kwargs):
        if path.name == "project.yaml" and path.parent.parent == projects:
            resolved.append(path.parent.name)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe_resolution)
    result = service.rebuild_development_projects(
        projects,
        parser=observe_parser,
        schema_bytes=compositions._schema_path().read_bytes(),
    )

    assert result["status"] == "completed"
    assert result["scanned"] == len(project_ids)
    assert result["reused"] == len(project_ids) - 1
    assert result["changed"] == 1
    assert result["manifest_parse_validation_calls"] == 1
    assert result["timings_ms"]["manifest_parse_validation"] >= 0
    assert len(parsed) == 1
    assert sorted(resolved) == project_ids
    with closing(service._connect()) as con:
        persisted = con.execute(
            "SELECT payload_json FROM projection_journal WHERE operation_id=?",
            (result["operation_id"],),
        ).fetchone()
    assert persisted is not None
    persisted_payload = json.loads(persisted["payload_json"])
    assert persisted_payload["manifest_parse_validation_calls"] == 1
    assert persisted_payload["timings_ms"] == result["timings_ms"]
    assert service.project_for_component("scenario:changed")[0]["id"] == changed_id


def test_registry_projection_revalidates_when_validator_version_changes(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("validator-version", "scenario:validator-version"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)
    next_validator = "apreg.test/next"
    parsed: list[bytes] = []

    def observe_parser(raw: bytes, schema: bytes) -> dict:
        parsed.append(raw)
        return compositions._parse_project(raw, schema)

    revalidated = service.rebuild_development_projects(
        projects,
        parser=observe_parser,
        schema_bytes=compositions._schema_path().read_bytes(),
        validator_version=next_validator,
    )

    assert revalidated["status"] == "completed"
    assert revalidated["changed"] == 1
    assert revalidated["reused"] == 0
    assert revalidated["manifest_parse_validation_calls"] == 1
    assert revalidated["timings_ms"]["manifest_parse_validation"] >= 0
    assert len(parsed) == 1
    with closing(service._connect()) as con:
        report = con.execute(
            """SELECT vr.validator_version, vr.checked_digest
               FROM validation_report vr
               JOIN projection_source ps ON ps.source_id=vr.source_id
               WHERE ps.source_ref=? AND vr.validator_version=?
               ORDER BY vr.checked_at DESC, vr.report_id DESC LIMIT 1""",
            ("project:validator-version", next_validator),
        ).fetchone()
    assert report is not None
    assert report["validator_version"] == next_validator
    assert report["checked_digest"]

    def explode(*_args, **_kwargs):
        raise AssertionError("the same validator and source digest should reuse its report")

    reused = service.rebuild_development_projects(
        projects,
        parser=explode,
        schema_bytes=compositions._schema_path().read_bytes(),
        validator_version=next_validator,
    )
    assert reused["changed"] == 0
    assert reused["reused"] == 1
    assert reused["manifest_parse_validation_calls"] == 0
    assert reused["timings_ms"]["manifest_parse_validation"] == 0


def test_registry_projection_records_invalid_sources_without_indexing_them(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("valid", "scenario:valid"))
    broken = projects / "broken"
    broken.mkdir(parents=True)
    (broken / "project.yaml").write_text("schema: adaos.project.v1\nid: broken\n", encoding="utf-8")
    service = ApplicationRegistryProjection(tmp_path / "state")

    result = _rebuild(service, projects)

    assert result["status"] == "completed"
    assert result["indexed"] == 1
    assert result["invalid"] == 1
    assert result["manifest_parse_validation_calls"] == 2
    assert result["timings_ms"]["manifest_parse_validation"] >= 0
    assert [item["id"] for item in service.list_development_projects()] == ["valid"]
    assert service.validation_counts() == {"invalid": 1, "valid": 1}

    con = sqlite3.connect(service.db_path)
    try:
        statuses = dict(
            con.execute(
                "SELECT source_ref, validation_status FROM projection_source ORDER BY source_ref"
            ).fetchall()
        )
    finally:
        con.close()
    assert statuses == {"project:broken": "invalid", "project:valid": "valid"}


@pytest.mark.parametrize("workspace", [False, True])
def test_invalid_manifest_report_retains_last_known_good_project_binding(tmp_path: Path, workspace: bool) -> None:
    projects = tmp_path / "projects"
    project = _project("last-good", "scenario:last-good")
    _write_project(projects, project)
    service = ApplicationRegistryProjection(tmp_path / "state")
    rebuild = service.rebuild_workspace_projects if workspace else service.rebuild_development_projects
    refresh = service.refresh_workspace_manifest if workspace else service.refresh_development_manifest
    inspect = service.inspect_workspace_project_source if workspace else service.inspect_development_project_source
    list_projects = service.list_workspace_projects if workspace else service.list_development_projects
    validation = {"parser": compositions._parse_project, "schema_bytes": compositions._schema_path().read_bytes()}
    rebuild(projects, **validation)
    manifest = projects / "last-good" / "project.yaml"
    original, = list_projects()

    with closing(service._connect()) as con:
        prior_source = con.execute(
            "SELECT source_id,content_digest FROM projection_source WHERE source_ref=?",
            ("project:last-good",),
        ).fetchone()
    assert prior_source is not None

    manifest.write_text("schema: adaos.project.v1\nid: last-good\n", encoding="utf-8")
    result = rebuild(projects, **validation, allow_reuse=False)

    assert result["invalid"] == 1
    with closing(service._connect()) as con:
        report = con.execute(
            """SELECT status,checked_digest,last_known_good_digest
               FROM validation_report WHERE source_id=?
               ORDER BY rowid DESC LIMIT 1""",
            (prior_source["source_id"],),
        ).fetchone()
    assert report is not None
    assert report["status"] == "invalid"
    assert report["checked_digest"] != prior_source["content_digest"]
    assert report["last_known_good_digest"] == prior_source["content_digest"]
    assert list_projects() == []
    observation = inspect(manifest, **validation)
    binding = observation["projection"]["last_known_good_binding"]
    assert observation["source"]["status"] == "invalid"
    assert binding == {
        "status": "stale", "ref": "project:last-good", "title": original["title"],
        "version": original["version"], "primary_ref": "scenario:last-good",
        "source_digest": prior_source["content_digest"], "manifest_digest": original["manifest_digest"],
    }

    validator_version = "apreg.test/lkg-revalidate"
    revalidated = rebuild(projects, **validation, validator_version=validator_version)
    assert revalidated["invalid"] == 1
    with closing(service._connect()) as con:
        repeated_report = con.execute(
            """SELECT status,last_known_good_digest FROM validation_report
               WHERE source_id=? AND validator_version=?
               ORDER BY rowid DESC LIMIT 1""",
            (prior_source["source_id"], "apreg.test/lkg-revalidate"),
        ).fetchone()
    assert repeated_report is not None
    assert repeated_report["status"] == "invalid"
    assert repeated_report["last_known_good_digest"] == prior_source["content_digest"]
    assert inspect(manifest, **validation, validator_version=validator_version)["projection"]["last_known_good_binding"] == binding

    revised = _project("last-good", "scenario:corrected")
    _write_project(projects, revised)
    refresh(manifest, **validation)
    recovered = inspect(manifest, **validation)
    assert recovered["source"]["status"] == "valid"
    assert "last_known_good_binding" not in recovered["projection"]
    assert [row["primary_ref"] for row in list_projects()] == ["scenario:corrected"]

    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    assert rebuild(projects, **validation)["invalid"] == 1
    newer = inspect(manifest, **validation)["projection"]["last_known_good_binding"]
    assert newer["primary_ref"] == "scenario:corrected"
    assert newer["source_digest"] != binding["source_digest"]

    manifest.unlink()
    rebuild(projects, **validation)
    removed = inspect(manifest, **validation)
    assert removed["source"]["status"] == "missing"
    assert "last_known_good_binding" not in removed["projection"]


def test_exact_dev_source_diagnostics_compare_live_manifest_with_retained_validation(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    _write_project(projects, _project("target", "scenario:target"))
    _write_project(projects, _project("unrelated", "scenario:unrelated"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)
    monkeypatch.setattr(compositions, "_root_parent", lambda: projects)
    monkeypatch.setattr(compositions, "_registry_state_dir", lambda: service.state_dir)
    manifest = projects / "target" / "project.yaml"
    source_reads = []
    parse_calls = []
    original_read = Path.read_bytes
    original_parse = compositions._parse_project

    def read(path):
        if path.name == "project.yaml":
            source_reads.append(path)
        return original_read(path)

    def parse(raw, schema):
        parse_calls.append(raw)
        return original_parse(raw, schema)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(compositions, "_parse_project", parse)
    current = compositions.inspect_registry_project_source("target")
    assert current["project_ref"] == "project:target"
    assert current["source"]["status"] == "valid" and current["source"]["basis"] == "retained_report"
    assert current["projection"]["status"] == "current"
    assert source_reads == [manifest] and parse_calls == []
    last_good = current["source"]["content_digest"]

    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    changed = compositions.inspect_registry_project_source("target")
    assert changed["source"]["status"] == "invalid" and changed["source"]["errors"]
    assert changed["projection"] == {
        "status": "stale", "validation_status": "valid", "checked_digest": last_good,
        "last_known_good_digest": last_good,
    }
    assert source_reads == [manifest, manifest] and len(parse_calls) == 1
    assert service.get_development_project("target") is not None

    assert _rebuild(service, projects)["invalid"] == 1
    parse_calls.clear()
    quarantined = compositions.inspect_registry_project_source("target")
    assert quarantined["source"]["status"] == "invalid" and quarantined["source"]["basis"] == "retained_report"
    assert quarantined["projection"]["status"] == "current"
    assert quarantined["projection"]["last_known_good_digest"] == last_good and parse_calls == []


def test_rebuild_keeps_validation_failure_bound_to_the_manifest_that_was_parsed(tmp_path):
    projects = tmp_path / "projects"
    valid = _project("target", "scenario:target")
    _write_project(projects, valid)
    manifest = projects / "target" / "project.yaml"
    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    service = ApplicationRegistryProjection(tmp_path / "state")

    def parse_and_replace(raw, schema):
        _write_project(projects, valid)
        return compositions._parse_project(raw, schema)

    initial = service.rebuild_development_projects(
        projects, parser=parse_and_replace, schema_bytes=compositions._schema_path().read_bytes(),
    )
    assert initial["invalid"] == 1
    current = _rebuild(service, projects)
    assert current["invalid"] == 0 and current["changed"] == 1
    assert service.get_development_project("target") is not None


def test_rebuild_rechecks_legacy_invalid_report_bound_to_matching_source_bytes(tmp_path):
    from adaos.services.application_registry_projection import _project_projection_source_digest

    projects = tmp_path / "projects"
    valid = _project("target", "scenario:target")
    _write_project(projects, valid)
    manifest = projects / "target" / "project.yaml"
    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    service = ApplicationRegistryProjection(tmp_path / "state")
    assert _rebuild(service, projects)["invalid"] == 1

    _write_project(projects, valid)
    digest = _project_projection_source_digest(manifest.read_bytes(), None)
    with closing(service._connect()) as con, con:
        source_id = con.execute(
            "SELECT source_id FROM projection_source WHERE source_ref=?", ("project:target",),
        ).fetchone()[0]
        con.execute("UPDATE projection_source SET content_digest=? WHERE source_id=?", (digest, source_id))
        con.execute("""
            UPDATE validation_report SET checked_digest=?,
              payload_json=json_remove(payload_json,'$.exact_source_observation') WHERE source_id=?
        """, (digest, source_id))

    current = _rebuild(service, projects)
    assert current["invalid"] == 0 and current["changed"] == 1
    assert service.get_development_project("target") is not None


def test_rebuild_quarantines_oversized_readme_without_aborting_other_projects(tmp_path):
    projects = tmp_path / "projects"
    _write_project(projects, _project("target", "scenario:target"))
    _write_project(projects, _project("unrelated", "scenario:unrelated"))
    (projects / "target" / "README.md").write_bytes(b"x" * (128 * 1024 + 1))
    service = ApplicationRegistryProjection(tmp_path / "state")

    rebuilt = _rebuild(service, projects)
    assert rebuilt["invalid"] == 1 and rebuilt["indexed"] == 1
    assert service.get_development_project("target") is None
    assert service.get_development_project("unrelated") is not None


def test_single_manifest_refresh_rejects_source_replaced_during_validation(tmp_path):
    from adaos.services.application_registry_projection import ApplicationRegistryProjectionError

    projects = tmp_path / "projects"
    project = _project("target", "scenario:target")
    _write_project(projects, project)
    manifest = projects / "target" / "project.yaml"
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)
    before = service.get_development_project("target")

    def parse_and_replace(raw, schema):
        _write_project(projects, {**project, "catalog": {**project["catalog"], "title": "Externally changed"}})
        return compositions._parse_project(raw, schema)

    with pytest.raises(ApplicationRegistryProjectionError, match="Project source changed"):
        service.refresh_development_manifest(
            manifest, parser=parse_and_replace, schema_bytes=compositions._schema_path().read_bytes(),
        )
    assert service.get_development_project("target") == before


def test_addressed_project_update_supersedes_a_verification_deferred_seal(tmp_path):
    projects = tmp_path / "projects"
    value = _project("target", "scenario:target")
    _write_project(projects, value)
    service = ApplicationRegistryProjection(tmp_path / "state")
    epoch = service.start_epoch(runtime_instance_id="runtime.previous")
    _rebuild(service, projects)
    service.seal_epoch(epoch["epoch_id"], verify_snapshot=False)
    observed = service.snapshot_trust_state(for_startup=True)
    assert observed["reason"] == "seal_incomplete"

    _write_project(projects, {**value, "catalog": {**value["catalog"], "title": "Changed"}})
    service.refresh_development_manifest(projects / "target" / "project.yaml", parser=compositions._parse_project,
                                         schema_bytes=compositions._schema_path().read_bytes())
    assert service.latest_epoch()["seal_status"] == "superseded_by_mutation"
    assert service.get_development_project("target")["title"] == "Changed"
    service.start_epoch(runtime_instance_id="runtime.next", previous_snapshot_trust=observed)
    assert service.runtime_start_snapshot_trust_state()["reason"] == "epoch_dirty"
    assert service.navigation.interactive_navigation_readiness(require_prepared=True) == "preparing"


def test_registry_snapshot_trust_requires_closed_graceful_epoch(tmp_path: Path) -> None:
    service = ApplicationRegistryProjection(tmp_path / "state")
    absent = service.snapshot_trust_state()
    assert absent["reason"] == "registry_projection_absent"
    assert absent["sqlite_open_ms"] == 0

    epoch = service.start_epoch(runtime_instance_id="runtime.1")
    open_state = service.snapshot_trust_state()
    assert not open_state["trusted_snapshot"]
    assert open_state["reason"] == "epoch_open"
    startup_state = service.snapshot_trust_state(for_startup=True)
    assert startup_state["reason"] == "epoch_open"
    assert startup_state["runtime_instance_id"] == "runtime.1"
    assert startup_state["sqlite_quick_check_ms"] is None
    assert startup_state["sqlite_integrity_mode"] == "skipped_untrusted_epoch"

    sealed = service.seal_epoch(
        epoch["epoch_id"],
        shutdown_request_id="shutdown.1",
        shutdown_reason="test",
        shutdown_scope="runtime_retire",
    )
    trusted = service.snapshot_trust_state(for_startup=True)

    assert sealed["seal_status"] == "complete"
    assert sealed["timings_ms"]["sqlite_open"] >= 0
    assert sealed["timings_ms"]["integrity_check"] >= 0
    assert sealed["timings_ms"]["checkpoint"] >= 0
    assert trusted["trusted_snapshot"] is True
    assert trusted["sqlite_integrity_mode"] == "quick_check"
    assert trusted["sqlite_open_ms"] >= 0
    assert trusted["sqlite_epoch_query_ms"] >= 0
    assert trusted["sqlite_quick_check_ms"] >= 0
    assert trusted["shutdown_request_id"] == "shutdown.1"


def test_runtime_shutdown_closes_epoch_without_scanning_or_trusting_projection(tmp_path: Path, monkeypatch) -> None:
    service = ApplicationRegistryProjection(tmp_path)
    epoch = service.start_epoch(runtime_instance_id="runtime.1")

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("runtime shutdown scanned the projection")

    monkeypatch.setattr(service, "_source_watermark", unexpected_scan)
    monkeypatch.setattr(service, "_projection_digest", unexpected_scan)
    receipt = service.seal_epoch(epoch["epoch_id"], verify_snapshot=False)
    assert receipt["state"] == "closed"
    assert receipt["shutdown_kind"] == "graceful"
    assert receipt["seal_status"] == "verification_deferred"
    assert receipt["integrity"] is None and receipt["checkpoint"] is None
    assert not receipt["trusted"]
    assert service.latest_epoch()["epoch_id"] == epoch["epoch_id"]
    assert not service.snapshot_trust_state(for_startup=True)["trusted_snapshot"]


def test_shutdown_seal_checks_its_witness_and_defers_when_out_of_time(tmp_path, monkeypatch):
    import time
    from contextlib import closing

    service = ApplicationRegistryProjection(tmp_path)
    closed = service.start_epoch(runtime_instance_id="runtime.verified")
    receipt = service.seal_epoch(closed["epoch_id"], verification_budget_s=1.0)
    assert receipt["seal_status"] == "complete"
    previous = service.snapshot_trust_state(for_startup=True)
    assert previous["trusted_snapshot"] is True and previous["sqlite_seal_witness_ms"] >= 0
    with closing(service._connect()) as con:
        con.execute("UPDATE projection_epoch SET projection_digest=? WHERE epoch_id=?",
                    ("sha256:" + "0" * 64, closed["epoch_id"]))
        con.commit()
    assert service.snapshot_trust_state(for_startup=True)["reason"] == "snapshot_seal_witness_changed"

    open_epoch = service.start_epoch(runtime_instance_id="runtime.bounded")
    original = service._source_watermark
    clock = [time.perf_counter()]

    def finish_after_deadline(con):
        digest = original(con)
        clock[0] += 2
        return digest

    with monkeypatch.context() as slow:
        slow.setattr(service, "_source_watermark", finish_after_deadline)
        slow.setattr(time, "perf_counter", lambda: clock[0])
        receipt = service.seal_epoch(open_epoch["epoch_id"], verification_budget_s=1.0)
    assert receipt["seal_status"] == "verification_deferred"
    assert "projection_digest" not in receipt["timings_ms"]
    assert service.snapshot_trust_state(for_startup=True)["reason"] == "seal_incomplete"


def test_corrupt_snapshot_trust_is_retained_before_epoch_start_fails(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "applications" / "registry.sqlite3"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a SQLite database")
    original_bytes = db_path.read_bytes()
    service = ApplicationRegistryProjection(state_dir)

    trust = service.snapshot_trust_state()

    assert trust["trusted_snapshot"] is False
    assert trust["projection_status"] == "invalid"
    assert trust["reason"] == "sqlite_database_invalid"
    assert trust["sqlite_open_ms"] >= 0
    assert trust["sqlite_epoch_query_ms"] >= 0
    assert trust["sqlite_quick_check_ms"] is None
    assert trust["snapshot_failure_evidence"]["status"] == "retained"
    with pytest.raises(sqlite3.DatabaseError):
        service.start_epoch(
            runtime_instance_id="runtime.corrupt",
            previous_snapshot_trust=trust,
        )

    evidence_path = db_path.parent / "snapshot-failure-evidence.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["observations"][-1]["reason"] == "sqlite_database_invalid"
    assert db_path.read_bytes() == original_bytes


def test_registry_cli_preserves_only_the_addressed_invalid_snapshot(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from adaos.apps.cli.commands import dev_project
    from adaos.services.applications import registry_snapshot_evidence

    state = tmp_path / "state"
    service = ApplicationRegistryProjection(state)
    service.root.mkdir(parents=True)
    corrupt = b"not a SQLite database"
    service.db_path.write_bytes(corrupt)
    evidence = service.snapshot_trust_state()["snapshot_failure_evidence"]
    monkeypatch.setattr(dev_project, "_shared_registry_state", lambda: state)
    monkeypatch.setattr(registry_snapshot_evidence.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * 1024**3))

    runner = CliRunner()
    command = ["registry-preserve-invalid-snapshot", "--json", "--record-id"]
    wrong = runner.invoke(dev_project.app, [*command, "sha256:" + "0" * 64])
    assert wrong.exit_code == 2
    result = runner.invoke(dev_project.app, [*command, evidence["record_id"]])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    recovery = Path(receipt["recovery_path"])
    assert recovery.is_relative_to(state / "private_recovery")
    assert receipt["files"] == [{"file_name": service.db_path.name, "size_bytes": len(corrupt),
                                 "content_digest": "sha256:" + hashlib.sha256(corrupt).hexdigest()}]
    assert (recovery / service.db_path.name).read_bytes() == service.db_path.read_bytes() == corrupt
    assert service.snapshot_trust_state()["projection_status"] == "invalid"
    repeated = runner.invoke(dev_project.app, [*command, evidence["record_id"]])
    assert repeated.exit_code == 0 and json.loads(repeated.output) == receipt


def test_stopped_registry_replacement_recovers_after_the_invalid_file_is_parked(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from adaos.apps.cli.commands import dev_project
    from adaos.services.application_registry_projection import SnapshotReplacementPending
    from adaos.services.applications import registry_snapshot_evidence as recovery

    state = tmp_path / "state"
    service = ApplicationRegistryProjection(state)
    service.root.mkdir(parents=True)
    corrupt = b"not a SQLite database"
    service.db_path.write_bytes(corrupt)
    record_id = service.snapshot_trust_state()["snapshot_failure_evidence"]["record_id"]
    monkeypatch.setattr(dev_project, "_shared_registry_state", lambda: state)
    config = SimpleNamespace(node_id="node-qualified", subnet_id="sn_test")
    monkeypatch.setattr(dev_project, "get_ctx", lambda: SimpleNamespace(config=config))
    monkeypatch.setattr(recovery.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * 1024**3))
    runner = CliRunner()
    command = ["registry-replace-invalid-snapshot", "--json", "--record-id", record_id]
    denied = runner.invoke(dev_project.app, command)
    assert denied.exit_code == 2 and service.db_path.read_bytes() == corrupt

    stop = state / "supervisor" / "operator-stop.json"
    stop.parent.mkdir(exist_ok=True)
    stop.write_text(json.dumps({"schema": "adaos.supervisor.operator_stop.v1", "state": "confirmed",
                                "base_dir": str(tmp_path.resolve()), "node_id": config.node_id,
                                "subnet_id": config.subnet_id}), encoding="utf-8")
    rename = recovery.replace_with_retry

    def interrupt(source, destination):
        rename(source, destination)
        if source == service.db_path:
            raise OSError("interrupted after parking the invalid snapshot")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(recovery, "replace_with_retry", interrupt)
        failed = runner.invoke(dev_project.app, command)
        assert failed.exit_code == 2 and recovery.registry_snapshot_replacement_pending(state)
    assert not service.db_path.exists()
    with pytest.raises(SnapshotReplacementPending):
        service.start_epoch(runtime_instance_id="runtime.blocked")
    assert service.diagnostics()["startup_status_reason"] == "snapshot_replacement_pending"
    assert not service.db_path.exists()

    resumed = runner.invoke(dev_project.app, command)
    assert resumed.exit_code == 0, resumed.output
    receipt = json.loads(resumed.output)
    assert receipt["status"] == "rebuild_required" and not recovery.registry_snapshot_replacement_pending(state)
    assert (Path(receipt["recovery_path"]) / service.db_path.name).read_bytes() == corrupt
    assert service.snapshot_trust_state()["reason"] == "registry_projection_absent"
    started = service.start_epoch(runtime_instance_id="runtime.replacement")
    assert started["state"] == "open"
    assert not service.runtime_start_snapshot_trust_state()["trusted_snapshot"]
    replacement_bytes = service.db_path.read_bytes()
    replay = runner.invoke(dev_project.app, command)
    assert replay.exit_code == 0 and json.loads(replay.output) == receipt
    assert service.db_path.read_bytes() == replacement_bytes


def test_invalid_snapshot_diagnostics_keep_the_native_wal_and_one_observation(tmp_path):
    import subprocess
    import sys

    service = ApplicationRegistryProjection(tmp_path / "state")
    with closing(service._connect()) as con:
        con.execute("CREATE TABLE damaged (id INTEGER PRIMARY KEY, payload TEXT)")
        con.execute("CREATE TABLE written (id INTEGER PRIMARY KEY, marker TEXT)")
        con.executemany("INSERT INTO damaged(payload) VALUES (?)", [("x" * 1000,)] * 100)
        con.execute("INSERT INTO written(marker) VALUES ('before')")
        con.commit()
        root = con.execute("SELECT rootpage FROM sqlite_schema WHERE name='damaged'").fetchone()[0]
        size = con.execute("PRAGMA page_size").fetchone()[0]
        assert con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    retain_wal = (
        "import os, sqlite3, sys\n"
        "connection = sqlite3.connect(sys.argv[1])\n"
        "connection.execute(\"UPDATE written SET marker='retained' WHERE id=1\")\n"
        "connection.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", retain_wal, str(service.db_path)], check=True, timeout=15)
    with service.db_path.open("r+b") as stream:
        stream.seek((root - 1) * size)
        stream.write(bytes(1))
    wal = service.db_path.with_name(service.db_path.name + "-wal")
    original = {path: path.read_bytes() for path in (service.db_path, wal)}
    first = service.diagnostics()["trusted_snapshot"]
    second = service.snapshot_trust_state()
    assert first["projection_status"] == second["projection_status"] == "invalid"
    assert first["snapshot_failure_evidence"]["record_id"] == second["snapshot_failure_evidence"]["record_id"]
    assert {path: path.read_bytes() for path in original} == original


def test_quick_check_integrity_failure_is_retained_without_mutating_database(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    service = ApplicationRegistryProjection(state_dir)
    with closing(service._connect()) as con:
        con.execute(
            "CREATE TABLE integrity_probe(id INTEGER PRIMARY KEY, payload TEXT)"
        )
        con.executemany(
            "INSERT INTO integrity_probe(payload) VALUES(?)",
            [("x" * 1000,) for _ in range(100)],
        )
        con.commit()
        root_page = con.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='integrity_probe'"
        ).fetchone()[0]
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        checkpoint = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert checkpoint[0] == 0

    db_path = service.db_path
    with db_path.open("r+b") as db:
        db.seek((root_page - 1) * page_size)
        db.write(b"\x00")
        db.flush()
    corrupted_bytes = db_path.read_bytes()

    trust = service.snapshot_trust_state()

    assert trust["trusted_snapshot"] is False
    assert trust["projection_status"] == "invalid"
    assert trust["reason"] == "sqlite_integrity_failed"
    assert trust["integrity"]
    assert trust["sqlite_open_ms"] >= 0
    assert trust["sqlite_epoch_query_ms"] >= 0
    assert trust["sqlite_quick_check_ms"] >= 0
    assert trust["snapshot_failure_evidence"]["status"] == "retained"
    evidence_path = service.snapshot_failure_evidence_path
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["observations"][-1]["reason"] == "sqlite_integrity_failed"
    assert evidence["observations"][-1]["integrity_result"] == trust["integrity"]
    assert db_path.read_bytes() == corrupted_bytes


def test_registry_runtime_start_trust_allows_current_open_epoch_to_use_projection(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("trusted", "scenario:trusted"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)
    previous_epoch = service.start_epoch(runtime_instance_id="runtime.previous")
    service.seal_epoch(previous_epoch["epoch_id"], shutdown_request_id="shutdown.previous")
    previous_trust = service.snapshot_trust_state()

    service.start_epoch(
        runtime_instance_id="runtime.current",
        previous_snapshot_trust=previous_trust,
    )

    assert service.snapshot_trust_state()["reason"] == "epoch_open"
    startup_trust = service.runtime_start_snapshot_trust_state()
    assert startup_trust["trusted_snapshot"] is True
    assert startup_trust["shutdown_request_id"] == "shutdown.previous"
    assert service.development_projects_ready(projects, require_trusted_runtime_start=True)


def test_registry_runtime_start_requires_full_rebuild_after_ungraceful_snapshot(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    _write_project(projects, _project("recovered", "scenario:recovered"))
    service = ApplicationRegistryProjection(tmp_path / "state")
    _rebuild(service, projects)
    service.start_epoch(runtime_instance_id="runtime.crashed")
    previous_trust = service.snapshot_trust_state()

    assert previous_trust["reason"] == "epoch_open"
    service.start_epoch(
        runtime_instance_id="runtime.restarted",
        previous_snapshot_trust=previous_trust,
    )
    assert not service.development_projects_ready(projects, require_trusted_runtime_start=True)

    def explode(*_args, **_kwargs):
        raise AssertionError("incremental reuse should not satisfy untrusted runtime recovery")

    reused = service.rebuild_development_projects(
        projects,
        parser=explode,
        schema_bytes=compositions._schema_path().read_bytes(),
    )

    assert reused["reused"] == 1
    assert reused["allow_reuse"] is True
    assert not service.development_projects_ready(projects, require_trusted_runtime_start=True)

    rebuilt = service.rebuild_development_projects(
        projects,
        parser=compositions._parse_project,
        schema_bytes=compositions._schema_path().read_bytes(),
        allow_reuse=False,
    )

    assert rebuilt["reused"] == 0
    assert rebuilt["changed"] == 1
    assert rebuilt["allow_reuse"] is False
    assert service.development_projects_ready(projects, require_trusted_runtime_start=True)


def test_registry_projection_indexes_application_store_inventory(tmp_path: Path) -> None:
    service = ApplicationRegistryProjection(tmp_path / "state")
    store = _FakeApplicationStore(tmp_path / "state" / "applications")

    result = service.rebuild_application_store(store, operation_id="store.test")

    assert result["status"] == "completed"
    assert result["indexed"] == 1
    assert result["releases_read"] == 1
    assert result["timings_ms"]
    assert all(value >= 0 for value in result["timings_ms"].values())
    assert {
        "row_transform_inclusive",
        "registry_lock_wait",
        "sqlite_open",
        "projection_materialization",
        "projection_seal",
    }.issubset(result["timings_ms"])
    with closing(service._connect()) as con:
        persisted = con.execute(
            "SELECT payload_json FROM projection_journal WHERE operation_id=?",
            ("store.test",),
        ).fetchone()
    assert persisted is not None
    assert json.loads(persisted["payload_json"])["timings_ms"] == result["timings_ms"]
    summaries = service.installed_summaries()
    assert len(summaries) == 1
    assert summaries[0]["application_id"] == "app_demo"
    assert summaries[0]["kind"] == "application"
    assert summaries[0]["title"] == "Demo App"
    assert summaries[0]["installed"] is True
    assert summaries[0]["local_beta_active"] is True
    assert summaries[0]["release_digest"] == _DIGEST_A

    channels = service.release_channel_pointers("app_demo")
    assert channels is not None
    assert channels["release_digest"] == _DIGEST_A
    assert channels["channels"] == {"stable": _DIGEST_A, "prerelease": _DIGEST_B}

    owners = service.applications_for_component("skill:demo")
    assert [item["application_id"] for item in owners] == ["app_demo"]

    profiles = service.application_permission_profiles(
        "app_demo",
        release_digest=_DIGEST_A,
        source_kind="application_store",
    )
    roles = service.application_roles(
        "app_demo",
        release_digest=_DIGEST_A,
        source_kind="application_store",
    )
    assert profiles[0]["release_digest"] == _DIGEST_A
    assert profiles[0]["required_permissions"] == ["workspace.read", "workspace.write"]
    assert [item["role_id"] for item in roles] == ["editor", "viewer"]
