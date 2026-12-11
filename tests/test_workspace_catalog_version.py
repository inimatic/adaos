from __future__ import annotations

from pathlib import Path
import json
import sqlite3
from types import SimpleNamespace

import pytest

from adaos.sdk.io.context import io_meta
from adaos.services.workspaces import index as workspace_index
from adaos.services.workspaces.relations import (
    BUILDER_PROJECT_PREVIEW,
    WebspaceRelationshipRegistry,
)


class _Sql:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self, *, read_only=False):
        return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True) if read_only else sqlite3.connect(self.path)


def test_workspace_catalog_version_changes_only_with_catalog_content(monkeypatch, tmp_path: Path) -> None:
    sql = _Sql(tmp_path / "catalog.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(
        workspace_index,
        "ystore_path_for_webspace",
        lambda webspace_id: tmp_path / f"{webspace_id}.yjs",
    )

    assert workspace_index.workspace_catalog_version() == 0
    created = workspace_index.ensure_workspace("dev1")
    assert workspace_index.workspace_catalog_version() == 1

    workspace_index.ensure_workspace("dev1")
    workspace_index.set_workspace_manifest(
        "dev1",
        display_name=created.display_name,
        kind=created.kind,
        home_scenario=created.home_scenario,
        source_mode=created.source_mode,
    )
    assert workspace_index.workspace_catalog_version() == 1

    workspace_index.set_workspace_manifest("dev1", home_scenario="builder")
    assert workspace_index.workspace_catalog_version() == 2
    workspace_index.delete_workspace("missing")
    assert workspace_index.workspace_catalog_version() == 2
    workspace_index.delete_workspace("dev1")
    assert workspace_index.workspace_catalog_version() == 3

    workspace_index.reset_webspaces([])
    assert workspace_index.workspace_catalog_version() == 4


def test_workspace_classification_is_a_read_only_owner_observation(monkeypatch, tmp_path):
    from adaos.services.applications.runtime_selection import application_workspace_is_dev

    sql = _Sql(tmp_path / "classification.db")
    ctx = SimpleNamespace(sql=sql)
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: ctx)
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    # An absent or pre-schema classification is not an admitted Workspace.
    with sql.connect() as con:
        con.execute("CREATE TABLE y_workspaces(workspace_id TEXT PRIMARY KEY, path TEXT, created_at INTEGER)")
    assert workspace_index.get_workspace_kind("missing") is None
    assert application_workspace_is_dev(ctx, "missing") is None
    with sql.connect() as con:
        assert {row[1] for row in con.execute("PRAGMA table_info(y_workspaces)")} == {
            "workspace_id", "path", "created_at",
        }
    # The ordinary owner prepares and writes the manifest.
    workspace_index.ensure_workspace("known")
    version = workspace_index.workspace_catalog_version()
    def no_schema(*_):
        raise AssertionError("classification reentered Workspace schema owner")
    with monkeypatch.context() as guard:
        guard.setattr(workspace_index, "_ensure_schema", no_schema)
        with sql.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            assert workspace_index.get_workspace_kind("known") == "workspace"
            assert application_workspace_is_dev(ctx, "known") is False
            assert workspace_index.get_workspace_kind("missing") is None
    assert workspace_index.workspace_catalog_version() == version


def test_addressed_manifest_observation_projects_defaults_without_writer_or_schema(monkeypatch, tmp_path):
    sql = _Sql(tmp_path / "manifest-observation.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    with sql.connect() as con:
        con.execute("CREATE TABLE y_workspaces(workspace_id TEXT PRIMARY KEY, path TEXT, created_at INTEGER)")
    with pytest.raises(sqlite3.OperationalError):
        workspace_index.observe_workspace_manifest("missing")
    with sql.connect() as con:
        assert len(con.execute("PRAGMA table_info(y_workspaces)").fetchall()) == 3

    workspace_index.ensure_workspace("legacy")
    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET display_name=NULL, kind=NULL, source_mode=NULL, "
                    "owner_scope=NULL, profile_scope=NULL WHERE workspace_id='legacy'")
    version = workspace_index.workspace_catalog_version()
    with monkeypatch.context() as guard:
        guard.setattr(workspace_index, "_ensure_schema", lambda *_: pytest.fail("observation prepared schema"))
        with sql.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            observed = workspace_index.observe_workspace_manifest("legacy")
            assert observed.workspace_id == "legacy" and observed.effective_kind == "workspace"
            assert workspace_index.observe_workspace_manifest("missing") is None
            assert writer.execute("SELECT display_name, kind, source_mode FROM y_workspaces WHERE workspace_id='legacy'").fetchone() == (None, None, None)
    assert workspace_index.workspace_catalog_version() == version
    # Ordinary owner normalization is separately authorized and yields the
    # same manifest as the previously passive observation.
    assert workspace_index.get_workspace("legacy") == observed
    assert workspace_index.workspace_catalog_version() == version + 1


def test_workspace_schema_identity_detects_database_replacement_without_realpath(monkeypatch, tmp_path):
    from contextlib import closing
    path = tmp_path / "owner.db"
    with closing(sqlite3.connect(path)) as con:
        first = workspace_index._workspace_schema_identity(con)
        workspace_index._ensure_schema(con)
    # Keep the original inode alive while a different database occupies its
    # address; a process schema witness cannot authorize the replacement.
    path.rename(tmp_path / "old-owner.db")
    with closing(sqlite3.connect(path)) as con:
        original_resolve = Path.resolve
        def no_realpath(value, *args, **kwargs):
            if value == path:
                raise AssertionError("schema identity repeated realpath")
            return original_resolve(value, *args, **kwargs)
        monkeypatch.setattr(Path, "resolve", no_realpath)
        second = workspace_index._workspace_schema_identity(con)
        assert first != second
        workspace_index._ensure_schema(con)
        assert con.execute("SELECT count(*) FROM y_workspaces").fetchone()[0] == 0


def test_explicit_workspace_kind_is_not_overridden_by_legacy_suffix(monkeypatch, tmp_path: Path) -> None:
    sql = _Sql(tmp_path / "catalog.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(
        workspace_index,
        "ystore_path_for_webspace",
        lambda webspace_id: tmp_path / f"{webspace_id}.yjs",
    )

    workspace_index.ensure_workspace("named")
    WebspaceRelationshipRegistry(sql).ensure("named", purpose=BUILDER_PROJECT_PREVIEW)
    legacy = workspace_index.ensure_workspace("named-dev")
    assert legacy.effective_kind == "dev"
    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET kind=NULL WHERE workspace_id=?", ("named-dev",))
    version = workspace_index.workspace_catalog_version()
    assert workspace_index.get_workspace_kind("named-dev") == "dev"
    assert workspace_index.get_workspace_kind("missing") is None
    assert workspace_index.workspace_catalog_version() == version

    explicit = workspace_index.set_workspace_manifest(
        "named-dev",
        kind="workspace",
        source_mode="workspace",
    )
    assert explicit.effective_kind == "workspace"
    assert workspace_index.get_workspace_kind("named-dev") == "workspace"


def test_workspace_delete_removes_explicit_preview_relations(monkeypatch, tmp_path: Path) -> None:
    sql = _Sql(tmp_path / "catalog.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(
        workspace_index,
        "ystore_path_for_webspace",
        lambda webspace_id: tmp_path / f"{webspace_id}.yjs",
    )
    registry = WebspaceRelationshipRegistry(sql)
    workspace_index.ensure_workspace("builder-host")
    relation, _created = registry.ensure(
        "builder-host",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="shopping",
    )
    workspace_index.ensure_workspace("builder-host")
    workspace_index.ensure_workspace(relation.target_webspace_id)

    workspace_index.delete_workspace("builder-host")

    assert registry.get_outgoing("builder-host") is None
    assert registry.get_incoming(relation.target_webspace_id) is None

    workspace_index.ensure_workspace("another-builder")
    registry.ensure(
        "another-builder",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="shopping",
    )
    workspace_index.reset_webspaces([])
    assert registry.list() == []


def test_workspace_creation_retains_allocating_code_without_request_content(
    monkeypatch,
    tmp_path: Path,
) -> None:

    sql = _Sql(tmp_path / "origin.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(
        workspace_index,
        "ystore_path_for_webspace",
        lambda identifier: tmp_path / f"{identifier}.yjs",
    )
    with io_meta(
        {
            "turn_trace_id": "trace.origin",
            "source_message_id": "message.origin",
            "prompt": "PRIVATE",
            "token": "SECRET",
        }
    ):
        workspace_index.ensure_workspace("origin-test")
    with sql.connect() as con:
        row = con.execute(
            "SELECT created_at, origin_json FROM y_workspace_creation_audit WHERE workspace_id=?",
            ("origin-test",),
        ).fetchone()
    assert row is not None
    origin = json.loads(row[1])
    assert origin["function"] == "test_workspace_creation_retains_allocating_code_without_request_content"
    assert origin["source_message_id"] == "message.origin"
    assert "PRIVATE" not in row[1] and "SECRET" not in row[1]
    workspace_index.ensure_workspace("origin-test")
    with sql.connect() as con:
        retained = con.execute(
            "SELECT created_at FROM y_workspace_creation_audit WHERE workspace_id=?",
            ("origin-test",),
        ).fetchone()
    assert retained is not None
    assert retained[0] == row[0]
