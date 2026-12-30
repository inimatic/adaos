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
    BUILDER_SELF_HOST,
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


def test_native_workspace_classification_reuses_the_current_reader(monkeypatch, tmp_path):
    from adaos.adapters.db.sqlite_store import SQLite

    sql = SQLite(SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    opened = []
    connect = sql._connect_raw

    def observe_open(*, read_only=False, reusable_reader=False):
        connection = connect(read_only=read_only, reusable_reader=reusable_reader)
        if read_only:
            opened.append(connection)
        return connection

    monkeypatch.setattr(sql, "_connect_raw", observe_open)
    try:
        assert workspace_index.get_workspace_kind("known") is None
        with sql.connect() as writer:
            writer.execute("CREATE TABLE y_workspaces(workspace_id TEXT PRIMARY KEY, display_name TEXT, kind TEXT)")
            writer.execute("INSERT INTO y_workspaces VALUES ('known', 'Known', 'workspace')")
            writer.commit()
        assert workspace_index.get_workspace_kind("known") == "workspace"
        assert len(opened) == 2  # The failed pre-schema query discarded its reader.
        with sql.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE y_workspaces SET kind='dev' WHERE workspace_id='known'")
            assert workspace_index.get_workspace_kind("known") == "workspace"
            writer.commit()
        assert workspace_index.get_workspace_kind("known") == "dev"
        with sql.connect() as writer:
            writer.execute("DELETE FROM y_workspaces WHERE workspace_id='known'")
            writer.commit()
        assert workspace_index.get_workspace_kind("known") is None
        assert len(opened) == 2
    finally:
        sql.close_cached_readers()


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


def test_native_manifest_observation_shares_the_current_workspace_reader(monkeypatch, tmp_path):
    from adaos.adapters.db.sqlite_store import SQLite

    sql = SQLite(SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    initial = workspace_index.ensure_workspace("known")
    try:
        assert workspace_index.get_workspace_kind("known") == initial.effective_kind
        (_, reader), = sql._idle_readers
        with sql.connect() as writer:
            writer.execute("UPDATE y_workspaces SET display_name='Changed' WHERE workspace_id='known'")
            assert workspace_index.observe_workspace_manifest("known") == initial
            writer.commit()
        assert workspace_index.observe_workspace_manifest("known").display_name == "Changed"
        assert workspace_index.observe_workspace_manifest("missing") is None
        (_, current_reader), = sql._idle_readers
        assert current_reader is reader
    finally:
        sql.close_cached_readers()


def test_native_manifest_canonicalizes_owner_overlay_once_and_returns_detached_views(monkeypatch, tmp_path):
    sql = _Sql(tmp_path / "canonical-manifest.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    workspace_index.ensure_workspace("legacy")
    raw = {
        "installed": {"apps": [" app ", "app"], "removedWidgets": ["old"]},
        "pinnedWidgets": [{"id": "chart", "props": {"values": [1]}}],
        "desktop": {
            "pinnedApplications": [],
            "iconOrder": [" app ", "app"],
            "hiddenSections": [" section "],
            "iconMediaOverrides": {"app": {"kind": "icon"}},
            "topbar": [{"id": "legacy-ignored"}],
            "pageSchema": {"title": "legacy-ignored"},
        },
        "workspace": {"current_scenario": " ", "homeScenarioRef": {
            "id": " home ", "application_id": " app ", "title": "home",
        }},
    }
    expected = {
        "desktop": {
            "installed": {"apps": ["app"], "widgets": [], "removedApps": [], "removedWidgets": ["old"]},
            "pinnedWidgets": [{"id": "chart", "props": {"values": [1]}}],
            "pinnedApplications": [], "iconOrder": ["app"], "hiddenSections": ["section"],
            "iconMediaOverrides": {"app": {"kind": "icon"}},
        },
        "workspace": {"homeScenarioRef": {"scenario_id": "home", "application_id": "app"}, "currentScenario": ""},
    }
    encoded = json.dumps(expected, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET display_name=NULL, ui_overlay_json=? WHERE workspace_id='legacy'",
                    (json.dumps(raw),))
    version = workspace_index.workspace_catalog_version()
    normalize = workspace_index._normalize_ui_overlay_payload
    calls = []
    def counted(value):
        calls.append(value)
        return normalize(value)
    monkeypatch.setattr(workspace_index, "_normalize_ui_overlay_payload", counted)

    observed = workspace_index.observe_workspace_manifest("legacy")
    assert len(calls) == 1 and observed.ui_overlay_json == encoded
    assert observed.title == "legacy" and observed.effective_kind == "workspace"
    getters = {
        "ui_overlay": expected, "desktop_overlay": expected["desktop"], "workspace_overlay": expected["workspace"],
        "installed_overlay": expected["desktop"]["installed"],
        "pinned_widgets_overlay": expected["desktop"]["pinnedWidgets"],
        "pinned_applications_overlay": [], "topbar_overlay": [], "page_schema_overlay": {},
        "icon_order_overlay": ["app"], "widget_order_overlay": [], "hidden_sections_overlay": ["section"],
        "home_scenario_ref_overlay": expected["workspace"]["homeScenarioRef"], "current_scenario_overlay": None,
        "has_current_scenario_overlay": True, "has_pinned_applications_overlay": True,
        "has_topbar_overlay": False, "has_page_schema_overlay": False,
    }
    for name, value in getters.items():
        calls.clear()
        assert getattr(observed, name) == value, name
        assert len(calls) == 1, name
    observed.desktop_overlay["pinnedWidgets"][0]["props"]["values"].append(2)
    observed.installed_overlay["apps"].append("consumer-change")
    observed.home_scenario_ref_overlay["scenario_id"] = "consumer-change"
    assert observed.ui_overlay == expected
    # Observation did not repair raw legacy storage or advance its cut.
    assert workspace_index.workspace_catalog_version() == version
    with sql.connect(read_only=True) as con:
        assert con.execute("SELECT display_name, ui_overlay_json FROM y_workspaces WHERE workspace_id='legacy'").fetchone() == (
            None, json.dumps(raw))
    # A direct supplied manifest still passes through canonical revalidation.
    calls.clear()
    direct = workspace_index.WebspaceManifest("legacy", "old.yjs", observed.created_at,
        home_scenario=observed.home_scenario, ui_overlay_json=json.dumps(raw))
    assert direct.with_defaults() == observed and len(calls) == 1
    # Existing authorized native normalization uses one canonical owner pass,
    # and retains the same revision and persistence semantics.
    calls.clear()
    assert workspace_index.get_workspace("legacy") == observed
    assert len(calls) == 1 and workspace_index.workspace_catalog_version() == version + 1
    with sql.connect(read_only=True) as con:
        assert con.execute("SELECT ui_overlay_json FROM y_workspaces WHERE workspace_id='legacy'").fetchone() == (encoded,)


@pytest.mark.parametrize("raw_overlay", [
    None,
    "not-json",
    {"workspace": {"currentScenario": "editor", "homeScenarioRef": {"id": "home"}}},
    {"desktop": {"installed": {}, "pinnedWidgets": [], "pinnedApplications": [],
                 "iconOrder": [], "widgetOrder": [], "hiddenSections": []}},
    {"installed": {"apps": ["one", "one", " two "], "widgets": ["widget"]},
     "pinnedWidgets": [{"id": " first ", "type": " chart ", "props": {"labels": ["A"]}},
                       {"id": "first"}, {"type": "invalid"}, None],
     "pinnedApplications": [" first ", "first"], "iconOrder": ["x", "x"], "widgetOrder": ["first"]},
    {"desktop": {
        "installed": {"apps": ["a"], "widgets": ["w"], "removedApps": ["b"], "removedWidgets": ["q"]},
        "pinnedWidgets": [{"id": "chart", "type": "chart", "props": {"labels": ["one"]}}],
        "pinnedApplications": ["app-one"], "iconOrder": ["app-one"], "widgetOrder": ["chart"],
        "hiddenSections": ["hidden"], "iconMediaOverrides": {"app-one": {"src": "fixture.png"}},
        "topbar": [{"id": "legacy"}], "pageSchema": {"title": "legacy"},
    }, "workspace": {"currentScenario": "editor"}},
])
def test_aggregate_overlay_projects_exact_previous_fields_with_one_decode(raw_overlay, monkeypatch):
    from adaos.services.scenario import webspace_runtime
    payload = json.dumps(raw_overlay) if isinstance(raw_overlay, dict) else raw_overlay
    row = workspace_index.WebspaceManifest("desktop", "fixture.yjs", 0, ui_overlay_json=payload)
    original = workspace_index._decode_ui_overlay_json
    decodes = []
    def decode(value):
        decodes.append(value)
        return original(value)
    monkeypatch.setattr(workspace_index, "_decode_ui_overlay_json", decode)
    # Exact previous shape derived independently through the native individual
    # properties, including explicitly empty and legacy/default declarations.
    before = {
        "webspace_id": "desktop", "source": "workspace_manifest_overlay",
        "has_overlay": row.has_ui_overlay, "has_installed": row.has_installed_overlay,
        "has_pinned_widgets": row.has_pinned_widgets_overlay, "has_topbar": row.has_topbar_overlay,
        "has_page_schema": row.has_page_schema_overlay, "has_icon_order": row.has_icon_order_overlay,
        "has_widget_order": row.has_widget_order_overlay, "desktop": row.desktop_overlay,
        "installed": row.installed_overlay,
        "pinned_widgets": webspace_runtime._normalize_overlay_widget_entries(row.pinned_widgets_overlay),
        "topbar": row.topbar_overlay, "page_schema": row.page_schema_overlay,
        "icon_order": row.icon_order_overlay, "widget_order": row.widget_order_overlay,
    }
    assert len(decodes) > 10
    decodes.clear()
    after = webspace_runtime._workspace_overlay_observation("desktop", row)
    assert after == before and decodes == [payload]
    assert webspace_runtime._fingerprint_json_like(after) == webspace_runtime._fingerprint_json_like(before)
    if after["pinned_widgets"]:
        # The duplicated presentation fields must not alias one another or
        # the owner row; old consumers receive independent mutable copies.
        after["pinned_widgets"][0].setdefault("props", {})["labels"] = ["consumer change"]
        assert after["desktop"] == before["desktop"]
        assert webspace_runtime._workspace_overlay_observation("desktop", row) == before


def test_current_identity_overlay_never_enters_workspace_initializer_or_writer(monkeypatch, tmp_path):
    from adaos.services.scenario import webspace_runtime
    sql = _Sql(tmp_path / "identity-native-owner.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    workspace_index.ensure_workspace("room")
    workspace_index.ensure_workspace("scope-changed")
    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET kind='dev', source_mode='dev' WHERE workspace_id='scope-changed'")
        con.execute("UPDATE y_workspaces SET display_name=NULL, kind=NULL, source_mode=NULL, "
                    "ui_overlay_json=? WHERE workspace_id='room'",
                    (json.dumps({"desktop": {"pinnedApplications": ["app-one"]}}),))
    version = workspace_index.workspace_catalog_version()
    expected = webspace_runtime._scenario_identity_desktop_overlay("room", workspace_row=workspace_index.observe_workspace_manifest("room"))
    with monkeypatch.context() as guard:
        guard.setattr(workspace_index, "_ensure_schema", lambda *_: pytest.fail("bound identity initialized schema"))
        guard.setattr(workspace_index, "get_workspace", lambda *_: pytest.fail("bound identity normalized owner"))
        guard.setattr(workspace_index, "ensure_workspace", lambda *_: pytest.fail("bound identity created Workspace"))
        with sql.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            assert webspace_runtime._observe_current_identity_desktop_overlay("room") == expected
            assert webspace_runtime._observe_current_identity_desktop_overlay("missing") is None
            assert webspace_runtime._observe_current_identity_desktop_overlay("scope-changed") is None
            assert writer.execute("SELECT display_name, kind, source_mode FROM y_workspaces WHERE workspace_id='room'").fetchone() == (None, None, None)
    assert workspace_index.workspace_catalog_version() == version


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


def test_builder_child_keeps_its_catalog_group_when_host_opens_an_application(monkeypatch, tmp_path):
    sql = _Sql(tmp_path / "catalog.db")
    monkeypatch.setattr(workspace_index, "get_ctx", lambda: SimpleNamespace(sql=sql))
    monkeypatch.setattr(workspace_index, "ystore_path_for_webspace", lambda target: tmp_path / f"{target}.yjs")
    monkeypatch.setenv("ADAOS_BUILDER_SCENARIO_IDS", "builder")
    registry = WebspaceRelationshipRegistry(sql)
    workspace_index.ensure_workspace("host")
    registry.ensure("host", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    workspace_index.ensure_workspace("host-dev")
    workspace_index.set_workspace_manifest("host-dev", home_scenario="builder")
    registry.ensure("host-dev", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="notes")
    workspace_index.ensure_workspace("host-dev-dev")

    registry.ensure("host", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="notes")
    catalog = workspace_index.observe_catalog(("host-dev", "host-dev-dev"), discoverable=True)
    assert catalog.preview_purposes == {
        "host-dev": BUILDER_PROJECT_PREVIEW,
        "host-dev-dev": BUILDER_SELF_HOST,
    }
    scoped_catalog = workspace_index.observe_catalog(("host-dev-dev",), discoverable=True)
    assert scoped_catalog.preview_purposes == {"host-dev-dev": BUILDER_SELF_HOST}
    assert registry.get_incoming("host-dev-dev").purpose == BUILDER_PROJECT_PREVIEW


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
