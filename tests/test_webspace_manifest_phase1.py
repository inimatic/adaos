from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import sqlite3
import sys
import threading
import time
import types
from types import SimpleNamespace

import pytest

from adaos.services.agent_context import get_ctx
if "y_py" not in sys.modules and importlib.util.find_spec("y_py") is None:
    sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
if "ypy_websocket" not in sys.modules and importlib.util.find_spec("ypy_websocket") is None:
    ystore_mod = types.SimpleNamespace(BaseYStore=object, YDocNotFound=RuntimeError)
    sys.modules["ypy_websocket"] = types.SimpleNamespace(ystore=ystore_mod)
    sys.modules["ypy_websocket.ystore"] = ystore_mod

from adaos.services.scenario import webspace_runtime as webspace_runtime_module
from adaos.services.io_web import desktop as desktop_module
from adaos.services.workspaces import index as workspace_index_module
from adaos.services.workspaces import (
    ensure_workspace,
    get_workspace_desktop_overlay,
    get_workspace,
    get_workspace_installed_overlay,
    get_workspace_overlay,
    get_workspace_pinned_widgets_overlay,
    get_workspace_pinned_applications_overlay,
    get_workspace_topbar_overlay,
    get_workspace_page_schema_overlay,
    get_workspace_icon_order_overlay,
    get_workspace_widget_order_overlay,
    get_workspace_hidden_sections_overlay,
    get_workspace_home_scenario_ref_overlay,
    get_workspace_current_scenario_overlay,
    has_workspace_overlay,
    normalize_workspaces,
    set_workspace_installed_overlay,
    set_workspace_icon_order_overlay,
    set_workspace_pinned_widgets_overlay,
    set_workspace_pinned_applications_overlay,
    set_workspace_topbar_overlay,
    set_workspace_page_schema_overlay,
    set_workspace_widget_order_overlay,
    set_workspace_hidden_sections_overlay,
    set_workspace_home_scenario_ref_overlay,
    set_workspace_current_scenario_overlay,
    set_workspace_manifest,
)


class _FakeTxn:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeMap(dict):
    def set(self, txn, key: str, value: object) -> None:  # noqa: ARG002
        self[key] = value


class _FakeYJson:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def to_json(self) -> object:
        return self._payload


class _FakeDoc:
    def __init__(self, state: dict[str, _FakeMap]) -> None:
        self._state = state

    def get_map(self, name: str) -> _FakeMap:
        return self._state.setdefault(name, _FakeMap())

    def begin_transaction(self) -> _FakeTxn:
        return _FakeTxn()


class _FakeAsyncDoc:
    def __init__(self, state: dict[str, _FakeMap]) -> None:
        self._state = state

    async def __aenter__(self) -> _FakeDoc:
        return _FakeDoc(self._state)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeSyncDoc:
    def __init__(self, state: dict[str, _FakeMap]) -> None:
        self._state = state

    def __enter__(self) -> _FakeDoc:
        return _FakeDoc(self._state)

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _patch_reload_dependencies(
    monkeypatch,
    captured: list[tuple[str, str, bool | None]],
    emitted: list[tuple[str, dict[str, object], str]],
    *,
    current_scenario: str | None = None,
    scenario_exists=None,
) -> None:
    class _Bus:
        def publish(self, _event) -> None:
            return None

    fake_ctx = SimpleNamespace(bus=_Bus(), paths=get_ctx().paths)
    fake_state = {"ui": _FakeMap()}
    if current_scenario:
        fake_state["ui"]["current_scenario"] = current_scenario

    async def _fake_seed(webspace_id: str, scenario_id: str, *, dev: bool | None = None) -> None:
        captured.append((webspace_id, scenario_id, dev))

    async def _fake_project(
        webspace_id: str,
        scenario_id: str,
        *,
        dev: bool | None = None,
        emit_event: bool = True,  # noqa: ARG001
    ) -> None:
        captured.append((webspace_id, scenario_id, dev))

    async def _fake_sync_listing(_webspace_ids=None) -> None:
        return None

    async def _fake_rebuild(self, webspace_id: str, **_kwargs):
        return SimpleNamespace(webspace_id=webspace_id)

    monkeypatch.setattr(webspace_runtime_module, "_seed_webspace_from_scenario", _fake_seed)
    monkeypatch.setattr(webspace_runtime_module, "_project_webspace_from_scenario", _fake_project)
    monkeypatch.setattr(webspace_runtime_module, "_sync_webspace_listing", _fake_sync_listing)
    monkeypatch.setattr(webspace_runtime_module.WebspaceScenarioRuntime, "rebuild_webspace_async", _fake_rebuild)
    monkeypatch.setattr(webspace_runtime_module, "async_get_ydoc", lambda _webspace_id: _FakeAsyncDoc(fake_state))
    monkeypatch.setattr(webspace_runtime_module, "get_ctx", lambda: fake_ctx)
    if scenario_exists is None:
        monkeypatch.setattr(webspace_runtime_module, "_scenario_exists_for_switch", lambda scenario_id, *, space: True)
    else:
        monkeypatch.setattr(webspace_runtime_module, "_scenario_exists_for_switch", scenario_exists)
    monkeypatch.setattr(
        webspace_runtime_module,
        "emit",
        lambda bus, topic, payload, source: emitted.append((topic, dict(payload), source)),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway",
        types.SimpleNamespace(
            y_server=SimpleNamespace(rooms={}),
            reset_live_webspace_room=lambda _webspace_id, close_reason="webspace_reload": {},
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        types.SimpleNamespace(reset_ystore_for_webspace=lambda _webspace_id: None),
    )


def _pair_preview(source):
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry, BUILDER_PROJECT_PREVIEW

    ensure_workspace(source)
    relation, _ = WebspaceRelationshipRegistry().ensure(
        source, purpose=BUILDER_PROJECT_PREVIEW,
    )
    return relation.target_webspace_id


@pytest.mark.parametrize("operation", ["rename", "pin"])
def test_workspace_metadata_writes_preserve_newer_selection_and_desktop_fields(monkeypatch, operation):
    webspace = f"workspace-owner-merge-{operation}"
    ensure_workspace(webspace)
    set_workspace_current_scenario_overlay(webspace, "applications")
    observe = workspace_index_module.ensure_workspace
    intervened = False

    def observe_then_commit(workspace_id):
        nonlocal intervened
        row = observe(workspace_id)
        if workspace_id == webspace and not intervened:
            intervened = True
            set_workspace_current_scenario_overlay(webspace, "media_center")
            set_workspace_icon_order_overlay(webspace, ["notes"])
        return row

    monkeypatch.setattr(workspace_index_module, "ensure_workspace", observe_then_commit)
    if operation == "rename":
        set_workspace_manifest(webspace, display_name="Retitled")
    else:
        set_workspace_pinned_applications_overlay(webspace, ["mail"])

    current = get_workspace(webspace)
    assert intervened
    assert current.current_scenario_overlay == "media_center"
    assert current.icon_order_overlay == ["notes"]
    if operation == "rename":
        assert current.display_name == "Retitled"
    else:
        assert current.pinned_applications_overlay == ["mail"]


def test_workspace_selection_revision_tracks_commits_and_reselection() -> None:
    webspace = "selector-native-revision"
    created = ensure_workspace(webspace)
    selected = set_workspace_current_scenario_overlay(webspace, "applications")
    assert created.selection_revision and selected.selection_revision != created.selection_revision

    renamed = set_workspace_manifest(webspace, display_name="Retitled")
    pinned = set_workspace_pinned_applications_overlay(webspace, ["notes"])
    assert renamed.selection_revision == pinned.selection_revision == selected.selection_revision

    version = workspace_index_module.workspace_catalog_version()
    reselected = set_workspace_current_scenario_overlay(webspace, "applications")
    assert reselected.selection_revision != selected.selection_revision
    assert workspace_index_module.workspace_catalog_version() == version

    first_home = set_workspace_manifest(webspace, home_scenario="editor")
    second_home = set_workspace_manifest(webspace, home_scenario="web_desktop")
    assert len({reselected.selection_revision, first_home.selection_revision, second_home.selection_revision}) == 3
    assert workspace_index_module.observe_workspace_manifest(webspace) == second_home
    assert workspace_index_module.observe_workspace_manifest(webspace).selection_revision == second_home.selection_revision


def test_workspace_selection_revision_fences_a_legacy_native_write_and_replacement() -> None:
    webspace = "selector-legacy-revision"
    original = ensure_workspace(webspace)
    sql = get_ctx().sql
    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET ui_overlay_json=? WHERE workspace_id=?",
                    ('{"current_scenario":"applications"}', webspace))
        rolled_back = con.execute("SELECT selection_revision FROM y_workspaces WHERE workspace_id=?",
                                  (webspace,)).fetchone()[0]
        assert rolled_back != original.selection_revision
        con.rollback()
    assert workspace_index_module.observe_workspace_manifest(webspace).selection_revision == original.selection_revision

    with sql.connect() as con:
        con.execute("UPDATE y_workspaces SET ui_overlay_json=? WHERE workspace_id=?",
                    ('{"current_scenario":"applications"}', webspace))
        con.commit()
    changed = workspace_index_module.observe_workspace_manifest(webspace)
    assert changed.current_scenario_overlay == "applications"
    assert changed.selection_revision not in {original.selection_revision, rolled_back}

    workspace_index_module.reset_webspaces([changed])
    replacement = workspace_index_module.observe_workspace_manifest(webspace)
    assert replacement.current_scenario_overlay == "applications"
    assert replacement.selection_revision not in {original.selection_revision, changed.selection_revision}


def test_webspace_service_create_persists_manifest(monkeypatch) -> None:
    preview = _pair_preview("prompt-lab")
    async def _fake_seed(_webspace_id: str, _scenario_id: str, *, dev: bool | None = None) -> None:
        return None

    async def _fake_sync_listing(_webspace_ids=None) -> None:
        return None

    monkeypatch.setattr(webspace_runtime_module, "_seed_webspace_from_scenario", _fake_seed)
    monkeypatch.setattr(webspace_runtime_module, "_sync_webspace_listing", _fake_sync_listing)

    info = asyncio.run(
        webspace_runtime_module.WebspaceService().create(
            preview,
            "Prompt Lab",
            scenario_id="prompt_engineer_scenario",
            dev=True,
        )
    )

    row = get_workspace(preview)
    assert row is not None
    assert row.kind == "dev"
    assert row.home_scenario == "prompt_engineer_scenario"
    assert row.source_mode == "dev"
    assert row.title == "DEV: Prompt Lab"
    assert info.kind == "dev"
    assert info.home_scenario == "prompt_engineer_scenario"
    assert info.source_mode == "dev"
    assert info.is_dev is True


def test_webspace_service_list_filters_by_manifest_kind(monkeypatch) -> None:
    preview = _pair_preview("dev-space")
    async def _fake_seed(_webspace_id: str, _scenario_id: str, *, dev: bool | None = None) -> None:
        return None

    async def _fake_sync_listing(_webspace_ids=None) -> None:
        return None

    monkeypatch.setattr(webspace_runtime_module, "_seed_webspace_from_scenario", _fake_seed)
    monkeypatch.setattr(webspace_runtime_module, "_sync_webspace_listing", _fake_sync_listing)

    service = webspace_runtime_module.WebspaceService()
    asyncio.run(service.create("regular-space", "Regular Space", scenario_id="web_desktop", dev=False))
    asyncio.run(service.create(preview, "Prompt Lab", scenario_id="prompt_engineer_scenario", dev=True))

    set_workspace_manifest(
        preview,
        display_name="Prompt Lab",
        kind="dev",
        source_mode="dev",
        home_scenario="prompt_engineer_scenario",
    )

    workspace_ids = {item.id for item in service.list(mode="workspace")}
    dev_ids = {item.id for item in service.list(mode="dev")}

    assert "regular-space" in workspace_ids
    assert preview not in workspace_ids
    assert preview in dev_ids


def test_webspace_listing_exposes_manifest_metadata(monkeypatch) -> None:
    preview = _pair_preview("metadata-space")
    async def _fake_seed(_webspace_id: str, _scenario_id: str, *, dev: bool | None = None) -> None:
        return None

    async def _fake_sync_listing(_webspace_ids=None) -> None:
        return None

    monkeypatch.setattr(webspace_runtime_module, "_seed_webspace_from_scenario", _fake_seed)
    monkeypatch.setattr(webspace_runtime_module, "_sync_webspace_listing", _fake_sync_listing)

    service = webspace_runtime_module.WebspaceService()
    asyncio.run(service.create(preview, "Metadata Space", scenario_id="prompt_engineer_scenario", dev=True))
    set_workspace_home_scenario_ref_overlay(
        preview,
        {"scenario_id": "prompt_engineer_scenario", "node_id": "member-01", "node_label": "Edge One"},
    )

    items = {item["id"]: item for item in webspace_runtime_module._webspace_listing()}
    row = items[preview]

    assert row["title"] == "DEV: Metadata Space"
    assert row["kind"] == "dev"
    assert row["home_scenario"] == "prompt_engineer_scenario"
    assert row["home_scenario_ref"] == {
        "scenario_id": "prompt_engineer_scenario",
        "node_id": "member-01",
        "node_label": "Edge One",
    }
    assert row["source_mode"] == "dev"


def test_workspace_home_scenario_ref_overlay_roundtrip() -> None:
    ensure_workspace("scenario-ref-space")

    set_workspace_home_scenario_ref_overlay(
        "scenario-ref-space",
        {"scenario_id": "infra_state", "node_id": "member-02", "node_label": "Infra Node"},
    )

    assert get_workspace_home_scenario_ref_overlay("scenario-ref-space") == {
        "scenario_id": "infra_state",
        "node_id": "member-02",
        "node_label": "Infra Node",
    }
    assert get_workspace_overlay("scenario-ref-space")["workspace"]["homeScenarioRef"]["scenario_id"] == "infra_state"


def test_workspace_current_scenario_overlay_roundtrip() -> None:
    ensure_workspace("current-scenario-space")

    set_workspace_current_scenario_overlay("current-scenario-space", "prompt_engineer_scenario")

    assert get_workspace_current_scenario_overlay("current-scenario-space") == "prompt_engineer_scenario"
    assert get_workspace_overlay("current-scenario-space")["workspace"]["currentScenario"] == "prompt_engineer_scenario"

    set_workspace_current_scenario_overlay("current-scenario-space", None)

    assert get_workspace_current_scenario_overlay("current-scenario-space") is None
    assert "workspace" not in get_workspace_overlay("current-scenario-space")


def test_workspace_current_scenario_overlay_honors_fast_busy_timeout() -> None:
    webspace_id = "current-scenario-fast-timeout"
    ensure_workspace(webspace_id)
    ctx = get_ctx()
    baseline = workspace_index_module.workspace_persistence_diagnostics_snapshot()
    blocker = ctx.sql.connect()
    try:
        blocker.execute("BEGIN IMMEDIATE")
        started = time.perf_counter()
        try:
            set_workspace_current_scenario_overlay(
                webspace_id,
                "media_center",
                busy_timeout_ms=50,
            )
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc).lower()
        else:
            raise AssertionError("overlay write unexpectedly bypassed the SQLite lock")
        elapsed_s = time.perf_counter() - started
    finally:
        blocker.rollback()
        blocker.close()

    snapshot = workspace_index_module.workspace_persistence_diagnostics_snapshot()
    assert elapsed_s < 1.0
    assert snapshot["overlay_fast_write_total"] >= baseline["overlay_fast_write_total"] + 1
    assert snapshot["overlay_fast_lock_total"] >= baseline["overlay_fast_lock_total"] + 1
    assert snapshot["overlay_fast_timeout_ms"] == 50
    assert snapshot["last_overlay_fast_write_ms"] < 1_000


def test_workspace_selector_observation_separates_writer_and_event_phases(monkeypatch) -> None:
    webspace_id = "selector-phase-observation"
    ensure_workspace(webspace_id)
    workspace_index_module.set_workspace_pinned_applications_overlay(webspace_id, ["preserved"])
    before_version = workspace_index_module.workspace_catalog_version()
    messages = []
    log = lambda message, *args: messages.append(message % args)
    monkeypatch.setattr(workspace_index_module._log, "info", log)
    monkeypatch.setattr(workspace_index_module._log, "debug", log)
    from adaos.services.yjs import projection_convergence as convergence

    request_id = "nav:selector-phase-observation"
    assert convergence.claim_navigation(webspace_id, request_id, target=convergence.NavigationTarget("editor"))
    receipt = convergence.confirm_navigation_selection(webspace_id, request_id, "editor")
    with monkeypatch.context() as prepared:
        prepared.setattr(workspace_index_module, "_ensure_schema",
                         lambda *_: pytest.fail("a confirmed selector must not initialize schema"))
        result = workspace_index_module.apply_navigation_selector_receipt(receipt)
    assert result["state"] == "ready"
    assert get_workspace_current_scenario_overlay(webspace_id) == "editor"
    assert get_workspace(webspace_id).pinned_applications_overlay == ["preserved"]
    assert workspace_index_module.workspace_catalog_version() == before_version + 1
    observation = next(item for item in messages if "workspace navigation selector observation" in item)
    assert request_id in observation and "failed=False" in observation
    for phase in ("navigation_fence", "sqlite_connect", "schema", "writer_admission",
                  "manifest_row_read", "overlay_merge", "manifest_update", "catalog_version",
                  "commit", "connection_exit", "event_emit", "receipt_mark"):
        assert phase in observation
    assert "preserved" not in observation

    same_request = "nav:selector-phase-observation-same-target"
    assert convergence.claim_navigation(webspace_id, same_request, target=convergence.NavigationTarget("editor"))
    same = convergence.confirm_navigation_selection(webspace_id, same_request, "editor")
    with monkeypatch.context() as prepared:
        prepared.setattr(workspace_index_module, "_ensure_schema",
                         lambda *_: pytest.fail("an exact no-op selector must not initialize schema"))
        assert workspace_index_module.apply_navigation_selector_receipt(same)["state"] == "ready"
    assert workspace_index_module.workspace_catalog_version() == before_version + 1


@pytest.mark.parametrize("missing", ["row", "table"])
@pytest.mark.parametrize("changed", [False, True])
def test_confirmed_selector_refuses_unavailable_catalog_cut_without_repair(monkeypatch, missing, changed) -> None:
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = f"selector-missing-{missing}-{changed}"
    ensure_workspace(webspace_id)
    set_workspace_current_scenario_overlay(webspace_id, "editor")
    before = workspace_index_module.observe_workspace_manifest(webspace_id)
    sql = get_ctx().sql
    with sql.connect() as con:
        con.execute("DELETE FROM workspace_catalog_state" if missing == "row" else "DROP TABLE workspace_catalog_state")
        con.commit()
    target = "other_editor" if changed else "editor"
    request = "nav:" + webspace_id
    assert convergence.claim_navigation(webspace_id, request, target=convergence.NavigationTarget(target))
    receipt = convergence.confirm_navigation_selection(webspace_id, request, target)
    monkeypatch.setattr(workspace_index_module, "_ensure_schema",
                        lambda *_: pytest.fail("a confirmed receipt cannot recover missing catalog state"))
    result = workspace_index_module.apply_navigation_selector_receipt(receipt)
    assert result["state"] == "failed" and result["reason"] == "selector_storage_error"
    assert workspace_index_module.observe_workspace_manifest(webspace_id) == before
    with sql.connect(read_only=True) as con:
        if missing == "row":
            assert con.execute("SELECT version FROM workspace_catalog_state").fetchall() == []
        else:
            assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_catalog_state'").fetchone()


def test_confirmed_selector_rolls_back_if_catalog_version_changes_inside_owner_transaction(monkeypatch) -> None:
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = "selector-owner-version-conflict"
    ensure_workspace(webspace_id)
    before = workspace_index_module.observe_workspace_manifest(webspace_id)
    before_version = workspace_index_module.workspace_catalog_version()
    sql = get_ctx().sql
    # Test-only anomalous second update inside the same SQLite transaction.
    # The exact current witness must refuse both writes, not publish a
    # guessed revision or a successful navigation selector.
    with sql.connect() as con:
        con.execute("""CREATE TRIGGER fixture_catalog_version_change
            AFTER UPDATE OF ui_overlay_json ON y_workspaces
            BEGIN UPDATE workspace_catalog_state SET version=version+1 WHERE singleton=1; END""")
        con.commit()
    request = "nav:selector-owner-version-conflict"
    assert convergence.claim_navigation(webspace_id, request, target=convergence.NavigationTarget("editor"))
    receipt = convergence.confirm_navigation_selection(webspace_id, request, "editor")
    monkeypatch.setattr(workspace_index_module, "_ensure_schema",
                        lambda *_: pytest.fail("a confirmed receipt cannot initialize schema"))
    result = workspace_index_module.apply_navigation_selector_receipt(receipt)
    assert result["state"] == "failed" and result["reason"] == "selector_storage_error"
    assert workspace_index_module.observe_workspace_manifest(webspace_id) == before
    with sql.connect(read_only=True) as con:
        assert con.execute("SELECT version FROM workspace_catalog_state WHERE singleton=1").fetchone()[0] == before_version


def test_workspace_schema_is_applied_once_per_database_under_concurrency(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "workspace-schema.db"
    original_apply = workspace_index_module._apply_workspace_schema
    apply_count = 0
    count_lock = threading.Lock()

    def _counted_apply(con):
        nonlocal apply_count
        with count_lock:
            apply_count += 1
        time.sleep(0.02)
        original_apply(con)

    monkeypatch.setattr(workspace_index_module, "_apply_workspace_schema", _counted_apply)

    def _ensure() -> None:
        con = sqlite3.connect(db_path)
        try:
            workspace_index_module._ensure_schema(con)
        finally:
            con.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: _ensure(), range(12)))

    snapshot = workspace_index_module.workspace_persistence_diagnostics_snapshot()
    assert apply_count == 1
    assert snapshot["schema_cache_hit_total"] >= 11


def test_confirmed_current_scenario_overlay_retries_sqlite_lock(monkeypatch) -> None:
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = "deferred-overlay-space"
    ensure_workspace(webspace_id)
    set_workspace_current_scenario_overlay(webspace_id, "web_desktop")
    request_id = "nav:deferred-overlay"
    target = convergence.NavigationTarget("media_center")
    assert convergence.claim_navigation(webspace_id, request_id, target=target)
    receipt = convergence.confirm_navigation_selection(webspace_id, request_id, target.scenario_id)

    recovered = threading.Event()
    allow_recovery = threading.Event()
    calls: list[bool] = []
    baseline = workspace_index_module.workspace_persistence_diagnostics_snapshot()
    original = workspace_index_module._persist_navigation_selector

    def _persist(confirmed, *, deferred=None) -> None:
        assert confirmed == receipt
        calls.append(deferred is not None)
        if len(calls) <= 2:
            raise sqlite3.OperationalError("database is locked")
        assert allow_recovery.wait(timeout=4.0)
        original(confirmed, deferred=deferred)
        recovered.set()

    with workspace_index_module._WORKSPACE_SCHEMA_LOCK:
        assert not workspace_index_module._PENDING_CURRENT_SCENARIO_OVERLAYS
        assert not workspace_index_module._INFLIGHT_CURRENT_SCENARIO_OVERLAYS
        assert workspace_index_module._CURRENT_SCENARIO_OVERLAY_WORKER is None
    monkeypatch.setattr(workspace_index_module, "_persist_navigation_selector", _persist)

    try:
        accepted = workspace_index_module.apply_navigation_selector_receipt(receipt)
        assert accepted["state"] == "deferred"
        assert accepted["pending"] is True
        assert get_workspace(webspace_id).current_scenario_overlay == "web_desktop"
    finally:
        allow_recovery.set()
    assert recovered.wait(timeout=2.0)
    deadline = time.time() + 2.0
    while time.time() < deadline:
        snapshot = workspace_index_module.workspace_persistence_diagnostics_snapshot()
        if snapshot["overlay_pending_total"] == 0 and not snapshot["overlay_worker_alive"]:
            break
        time.sleep(0.01)
    assert calls == [False, True, True]
    assert get_workspace(webspace_id).current_scenario_overlay == "media_center"
    assert convergence.navigation_selector_persistence(webspace_id, request_id)["state"] == "ready"
    assert snapshot["overlay_pending_total"] == 0
    assert snapshot["overlay_queued_total"] == 0
    assert snapshot["overlay_inflight_total"] == 0
    assert snapshot["overlay_retry_total"] >= baseline["overlay_retry_total"] + 1
    assert snapshot["overlay_recovered_total"] >= baseline["overlay_recovered_total"] + 1


def test_confirmed_selection_retry_is_bound_to_actual_commit_not_newer_intent(monkeypatch):
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = "manifest-confirmed-selector-retry"
    ensure_workspace(webspace_id)
    workspace_index_module.set_workspace_manifest(webspace_id, home_scenario="web_desktop")
    workspace_index_module.set_workspace_current_scenario_overlay(webspace_id, "web_desktop")
    workspace_index_module.set_workspace_pinned_applications_overlay(webspace_id, ["pin-preserved"])
    assert convergence.claim_navigation(
        webspace_id, "nav:confirmed", target=convergence.NavigationTarget("editor", set_home=True),
    )
    receipt = convergence.confirm_navigation_selection(webspace_id, "nav:confirmed", "editor")
    original = workspace_index_module._set_workspace_current_scenario_overlay
    queued = []

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(workspace_index_module, "_set_workspace_current_scenario_overlay", locked)
    monkeypatch.setattr(workspace_index_module, "_enqueue_current_scenario_overlay",
                        lambda webspace, pending: queued.append((webspace, pending)))
    result = workspace_index_module.apply_navigation_selector_receipt(receipt)
    assert result["state"] == "deferred"
    assert result["pending"] is True
    assert queued[0][1].deferred_selection.receipt == receipt
    assert queued[0][1].deferred_selection.expected_revision == get_workspace(webspace_id).selection_revision
    assert get_workspace(webspace_id).current_scenario_overlay == "web_desktop"
    assert get_workspace(webspace_id).home_scenario == "web_desktop"
    assert convergence.claim_navigation(
        webspace_id, "nav:rejected", target=convergence.NavigationTarget("missing"),
    )
    assert convergence.reject_navigation_before_materialization(webspace_id, "nav:rejected")
    monkeypatch.setattr(workspace_index_module, "_set_workspace_current_scenario_overlay", original)
    workspace_index_module._persist_navigation_selector(
        receipt, deferred=queued[0][1].deferred_selection,
    )
    row = get_workspace(webspace_id)
    assert row.current_scenario_overlay == "editor" and row.home_scenario == "editor"
    assert row.pinned_applications_overlay == ["pin-preserved"]
    assert convergence.navigation_selector_persistence(webspace_id, "nav:confirmed")["state"] == "ready"

    assert convergence.claim_navigation(
        webspace_id, "nav:home", target=convergence.NavigationTarget("editor", home_navigation=True),
    )
    latest = convergence.confirm_navigation_selection(webspace_id, "nav:home", "editor")
    with pytest.raises(convergence.NavigationSuperseded):
        workspace_index_module._persist_navigation_selector(receipt)
    assert workspace_index_module.apply_navigation_selector_receipt(latest)["state"] == "ready"
    row = get_workspace(webspace_id)
    assert row.current_scenario_overlay is None and row.home_scenario == "editor"
    assert row.pinned_applications_overlay == ["pin-preserved"]
    workspace_index_module.set_workspace_current_scenario_overlay(webspace_id, "manual-recovery")
    with pytest.raises(convergence.NavigationSuperseded):
        workspace_index_module._persist_navigation_selector(latest)


@pytest.mark.parametrize("transition", [
    "restart", "reselection", "revoked", "placement_changed", "writer_still_locked", "already_applied",
    "home_changed", "workspace_deleted",
])
def test_deferred_selector_recovers_only_the_accepted_native_cut(monkeypatch, transition):
    from collections import OrderedDict
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import desktop_applications
    from adaos.services.applications import runtime_selection
    from adaos.services.desktop_access import DesktopNavigationAccess, DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces.selection_recovery import read_deferred_selection
    from adaos.services.yjs import projection_convergence as convergence

    webspace = f"selector-recovery-{transition.replace('_', '-')}"
    ensure_workspace(webspace)
    if transition == "home_changed":
        set_workspace_manifest(webspace, home_scenario="media_center")
    previous = set_workspace_current_scenario_overlay(webspace, "applications")
    principal = DesktopPrincipal(SubjectRef("session", "original-session"), "original-session", time.time() + 120)
    binding = DesktopNavigationAccess(principal, (principal.actor, SubjectRef("user", "original-user")))
    target = convergence.NavigationTarget("media_center", home_navigation=transition == "home_changed",
                                          desktop_access=binding)
    request_id = "nav:selection-accepted"
    release_digest = "sha256:" + "a" * 64
    authority_digest = "sha256:" + "b" * 64
    identity = {"application_id": "media", "application_release_digest": release_digest,
                "runtime_authority_digest": authority_digest}
    assert convergence.claim_navigation(webspace, request_id, target=target)
    receipt = convergence.confirm_navigation_selection(webspace, request_id, "media_center", identity=identity)
    queued = []
    monkeypatch.setattr(workspace_index_module, "_enqueue_current_scenario_overlay", lambda _, pending: queued.append(pending))
    monkeypatch.setenv("ADAOS_SCENARIO_OVERLAY_BUSY_TIMEOUT_MS", "25")

    with sqlite3.connect(get_ctx().paths.state_dir() / "adaos.db", isolation_level=None) as external:
        external.execute("BEGIN IMMEDIATE")
        deferred = workspace_index_module.apply_navigation_selector_receipt(receipt)
        assert deferred["state"] == "deferred"
        assert workspace_index_module.observe_workspace_manifest(webspace).current_scenario_overlay == "applications"
        recorded = read_deferred_selection(webspace)
        assert recorded.receipt == receipt and recorded.expected_revision == previous.selection_revision
        assert queued[0].deferred_selection == recorded
        external.rollback()

        # A replacement Core has the durable owner rows and packages, but no
        # in-memory navigation request or selector retry from its predecessor.
        monkeypatch.setattr(convergence, "_selector_commits", OrderedDict())
        monkeypatch.setattr(convergence, "_navigation_requests", OrderedDict())
        monkeypatch.setattr(convergence, "_navigations", OrderedDict())
        checked = []

        def recheck(workspace_id, restored_principal, **kwargs):
            assert workspace_id == webspace and restored_principal == principal and kwargs["bound"] == binding
            checked.append(kwargs["release_digest"])
            if transition == "revoked":
                raise CallerAccessDenied("desktop_access_denied")

        def observe(_ctx, workspace_id, scenario_id, **_kwargs):
            assert (workspace_id, scenario_id) == (webspace, "media_center")
            digest = "sha256:" + "c" * 64 if transition == "placement_changed" else authority_digest
            return SimpleNamespace(authority=SimpleNamespace(application_id="media", release_digest=release_digest),
                                   digest=digest, admission_fact={"admission": "admitted"})

        monkeypatch.setattr(desktop_applications, "require_desktop_navigation_policy", recheck)
        monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation", observe)

        if transition == "reselection":
            reselected = set_workspace_current_scenario_overlay(webspace, "applications")
            assert reselected.selection_revision != previous.selection_revision
        elif transition == "home_changed":
            newer_home = set_workspace_manifest(webspace, home_scenario="web_desktop")
            assert newer_home.selection_revision != previous.selection_revision
        elif transition == "workspace_deleted":
            workspace_index_module.delete_workspace(webspace)
        elif transition == "already_applied":
            workspace_index_module._set_workspace_current_scenario_overlay(
                webspace, "media_center", require_existing=True,
                expected_selection_revision=recorded.expected_revision, next_selection_revision=recorded.next_revision,
            )
        elif transition == "writer_still_locked":
            external.execute("BEGIN IMMEDIATE")
            with pytest.raises(workspace_index_module.WorkspaceSelectionRecoveryUnavailable):
                workspace_index_module.recover_workspace_selection(previous)
            assert read_deferred_selection(webspace) == recorded
            external.rollback()

    if transition == "workspace_deleted":
        with pytest.raises(workspace_index_module.WorkspaceDeletedError):
            workspace_index_module.recover_workspace_selection(previous)
        assert workspace_index_module.observe_workspace_manifest(webspace) is None
        assert not checked
        return

    result = workspace_index_module.recover_workspace_selection(previous)
    if transition in {"restart", "writer_still_locked", "already_applied"}:
        assert result.current_scenario_overlay == "media_center" and result.selection_revision == recorded.next_revision
        assert workspace_index_module.recover_workspace_selection(result).selection_revision == result.selection_revision
    else:
        assert result.current_scenario_overlay == "applications"
    if transition == "home_changed":
        assert result.effective_home_scenario == "web_desktop"
    assert checked == ([] if transition in {"reselection", "already_applied", "home_changed"} else [release_digest])
    assert read_deferred_selection(webspace) is None
    assert convergence.navigation_selector_persistence(webspace) is None
    assert not convergence.navigation_request_known(webspace, request_id)


def test_operational_state_ignores_stale_live_current_when_manifest_home_is_explicit(monkeypatch) -> None:
    webspace_id = "manifest-home-beats-stale-live-current"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Stable Home",
        kind="workspace",
        source_mode="workspace",
        home_scenario="web_desktop",
    )
    monkeypatch.setattr(
        webspace_runtime_module,
        "_try_read_live_current_scenario",
        lambda _webspace_id: "prompt_engineer_scenario",
    )

    state = asyncio.run(webspace_runtime_module.describe_webspace_operational_state(webspace_id))

    assert state.current_scenario is None
    assert state.effective_home_scenario == "web_desktop"


def test_webspace_reload_defaults_to_manifest_home_scenario(monkeypatch) -> None:
    webspace_id = "ws-home"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Home Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario="prompt_engineer_scenario",
    )
    captured: list[tuple[str, str, bool | None]] = []
    emitted: list[tuple[str, dict[str, object], str]] = []
    _patch_reload_dependencies(monkeypatch, captured, emitted)

    result = asyncio.run(webspace_runtime_module.reload_webspace_from_scenario(webspace_id))

    assert captured == [(webspace_id, "prompt_engineer_scenario", None)]
    assert result["scenario_id"] == "prompt_engineer_scenario"
    assert result["scenario_resolution"] == "manifest_home"
    assert result["kind"] == "workspace"
    assert result["source_mode"] == "workspace"
    assert result["home_scenario"] == "prompt_engineer_scenario"
    assert emitted[-1][1]["scenario_id"] == "prompt_engineer_scenario"


def test_webspace_reload_sets_authoritative_selector_lease(monkeypatch) -> None:
    webspace_id = "ws-home-authoritative"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Home Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario="prompt_engineer_scenario",
    )
    captured: list[tuple[str, str, bool | None]] = []
    emitted: list[tuple[str, dict[str, object], str]] = []
    authoritative: list[tuple[str, str, str]] = []
    _patch_reload_dependencies(monkeypatch, captured, emitted)
    sys.modules["adaos.services.yjs.gateway"].note_authoritative_current_scenario = (  # type: ignore[attr-defined]
        lambda webspace_id, scenario_id, *, reason="scenario_switch": authoritative.append(
            (webspace_id, scenario_id, reason)
        )
    )

    result = asyncio.run(webspace_runtime_module.reload_webspace_from_scenario(webspace_id))

    assert result["scenario_id"] == "prompt_engineer_scenario"
    assert authoritative == [(webspace_id, "prompt_engineer_scenario", "reload:reseed")]


def test_webspace_reload_falls_back_to_current_scenario_for_legacy_manifest(monkeypatch) -> None:
    webspace_id = "ws-legacy"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Legacy Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario=None,
    )

    captured: list[tuple[str, str, bool | None]] = []
    emitted: list[tuple[str, dict[str, object], str]] = []
    _patch_reload_dependencies(monkeypatch, captured, emitted, current_scenario="legacy_prompt_scenario")

    result = asyncio.run(webspace_runtime_module.reload_webspace_from_scenario(webspace_id))

    assert captured == [(webspace_id, "legacy_prompt_scenario", None)]
    assert result["scenario_id"] == "legacy_prompt_scenario"
    assert result["scenario_resolution"] == "current_scenario"
    assert result["current_scenario_before"] == "legacy_prompt_scenario"
    assert emitted[-1][1]["scenario_id"] == "legacy_prompt_scenario"


def test_webspace_reload_preflight_falls_back_to_web_desktop_when_manifest_home_missing(monkeypatch) -> None:
    webspace_id = "ws-home-fallback"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Fallback Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario="infrascope",
    )

    captured: list[tuple[str, str, bool | None]] = []
    emitted: list[tuple[str, dict[str, object], str]] = []

    def _scenario_exists(scenario_id: str, *, space: str) -> bool:  # noqa: ARG001
        return scenario_id == "web_desktop"

    _patch_reload_dependencies(monkeypatch, captured, emitted, scenario_exists=_scenario_exists)

    result = asyncio.run(webspace_runtime_module.reload_webspace_from_scenario(webspace_id))

    assert captured == [(webspace_id, "web_desktop", None)]
    assert result["scenario_id"] == "web_desktop"
    assert result["scenario_resolution"] == "manifest_home_fallback"
    assert result["validation"]["requested_scenario_id"] == "infrascope"
    assert result["validation"]["resolved_scenario_id"] == "web_desktop"
    assert result["validation"]["fallback_applied"] is True
    assert emitted[-1][1]["scenario_id"] == "web_desktop"


def test_webspace_reset_deduplicates_recent_identical_recovery(monkeypatch) -> None:
    webspace_id = "ws-reset-dedupe"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Reset Dedupe",
        kind="workspace",
        source_mode="workspace",
        home_scenario="web_desktop",
    )
    captured: list[tuple[str, str, bool | None]] = []
    emitted: list[tuple[str, dict[str, object], str]] = []
    _patch_reload_dependencies(monkeypatch, captured, emitted)

    webspace_runtime_module._set_webspace_rebuild_status(
        webspace_id,
        status="ready",
        pending=False,
        action="reset",
        scenario_id="web_desktop",
        recovery_fingerprint="dup-reset-fp",
    )

    result = asyncio.run(
        webspace_runtime_module.reload_webspace_from_scenario(
            webspace_id,
            action="reset",
            event_payload={
                "_meta": {
                    "gateway_command_fingerprint": "dup-reset-fp",
                    "gateway_client": "events_ws:127.0.0.1:12345",
                    "gateway_command_seq": 7,
                    "cmd_id": "cmd-reset-1",
                }
            },
        )
    )

    assert result["accepted"] is True
    assert result["deduplicated"] is True
    assert result["skip_reason"] == "duplicate_recovery_request"
    assert result["scenario_id"] == "web_desktop"
    assert result["recovery_fingerprint"] == "dup-reset-fp"
    assert captured == []
    assert emitted == []

    rebuild = webspace_runtime_module.describe_webspace_rebuild_state(webspace_id)
    assert rebuild["recovery_duplicate_total"] >= 1
    assert rebuild["recovery_last_duplicate_reason"] == "duplicate_recovery_request"
    assert rebuild["recovery_last_command_client"] == "events_ws:127.0.0.1:12345"


def test_get_workspace_backfills_legacy_manifest_defaults() -> None:
    webspace_id = "legacy-dev-manifest"
    ctx = get_ctx()

    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", (webspace_id,))
        con.execute(
            "INSERT INTO y_workspaces(workspace_id, path, created_at, display_name) VALUES(?,?,?,?)",
            (webspace_id, "state/ystores/legacy-dev-manifest.sqlite3", 123456, "DEV: Legacy Dev"),
        )
        con.commit()

    row = get_workspace(webspace_id)

    assert row is not None
    assert row.kind == "dev"
    assert row.source_mode == "dev"
    assert row.home_scenario is None

    with ctx.sql.connect() as con:
        stored = con.execute(
            "SELECT kind, source_mode FROM y_workspaces WHERE workspace_id=?",
            (webspace_id,),
        ).fetchone()

    assert stored == ("dev", "dev")


def test_get_workspace_preserves_explicit_kind_despite_legacy_dev_suffix() -> None:
    webspace_id = "source-dev"
    ctx = get_ctx()

    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", (webspace_id,))
        con.execute(
            """
            INSERT INTO y_workspaces(
                workspace_id, path, created_at, display_name, kind, source_mode
            ) VALUES(?,?,?,?,?,?)
            """,
            (
                webspace_id,
                "state/ystores/source-dev.sqlite3",
                123456,
                "Source development",
                "workspace",
                "workspace",
            ),
        )
        con.commit()

    row = get_workspace(webspace_id)

    assert row is not None
    assert row.kind == "workspace"
    assert row.source_mode == "workspace"
    assert row.is_dev is False

    with ctx.sql.connect() as con:
        stored = con.execute(
            "SELECT kind, source_mode FROM y_workspaces WHERE workspace_id=?",
            (webspace_id,),
        ).fetchone()

    assert stored == ("workspace", "workspace")


def test_get_workspace_repairs_stale_ystore_path() -> None:
    webspace_id = "legacy-path-manifest"
    ctx = get_ctx()
    expected_path = str(workspace_index_module.ystore_path_for_webspace(webspace_id))
    assert expected_path.endswith(".ysnap")

    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", (webspace_id,))
        con.execute(
            "INSERT INTO y_workspaces(workspace_id, path, created_at, display_name) VALUES(?,?,?,?)",
            (webspace_id, "D:/old/adaos/.adaos/state/ystores/legacy-path-manifest.sqlite3", 123456, "Legacy Path"),
        )
        con.commit()

    row = get_workspace(webspace_id)

    assert row is not None
    assert row.path == expected_path

    with ctx.sql.connect() as con:
        stored = con.execute(
            "SELECT path FROM y_workspaces WHERE workspace_id=?",
            (webspace_id,),
        ).fetchone()

    assert stored == (expected_path,)


def test_ensure_workspace_persists_default_home_scenario_for_new_rows() -> None:
    webspace_id = "implicit-home-space"
    row = ensure_workspace(webspace_id)

    assert row.home_scenario == "web_desktop"
    assert row.effective_home_scenario == "web_desktop"

    ctx = get_ctx()
    with ctx.sql.connect() as con:
        stored = con.execute(
            "SELECT home_scenario FROM y_workspaces WHERE workspace_id=?",
            (webspace_id,),
        ).fetchone()

    assert stored == ("web_desktop",)


def test_workspace_index_coerces_nested_workspace_ids() -> None:
    row = ensure_workspace({"webspace_id": "desktop"})

    assert row.workspace_id == "desktop"
    assert get_workspace("{'webspace_id': 'desktop'}") is not None


def test_list_workspaces_dedupes_stringified_workspace_id_rows() -> None:
    ctx = get_ctx()
    ensure_workspace("desktop")
    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO y_workspaces(
                workspace_id, path, created_at, display_name,
                kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "{'webspace_id': 'desktop'}",
                "state/ystores/malformed-desktop.sqlite3",
                1,
                "Malformed Desktop",
                "workspace",
                "web_desktop",
                "workspace",
                None,
                None,
                None,
                None,
            ),
        )
        con.commit()

    rows = workspace_index_module.list_workspaces()

    assert [row.workspace_id for row in rows].count("desktop") == 1
    assert all(not str(row.workspace_id).startswith("{") for row in rows)


def test_workspace_index_rejects_new_unresolved_runtime_identity() -> None:
    with pytest.raises(ValueError, match="must be resolved"):
        ensure_workspace("$runtime.webspace_id")


def test_list_workspaces_hides_legacy_unresolved_runtime_identity(monkeypatch) -> None:
    ctx = get_ctx()
    ensure_workspace("desktop")
    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO y_workspaces(
                workspace_id, path, created_at, display_name,
                kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "$runtime.webspace_id",
                "state/ystores/unresolved-runtime.sqlite3",
                1,
                "$runtime.webspace_id",
                "workspace",
                "web_desktop",
                "workspace",
                None,
                None,
                None,
                None,
            ),
        )
        con.commit()

    workspace_index_module._WARNED_UNRESOLVED_WORKSPACE_IDS.discard(
        "$runtime.webspace_id"
    )
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        workspace_index_module._log,
        "warning",
        lambda message, workspace_id: warnings.append((message, workspace_id)),
    )
    rows = workspace_index_module.list_workspaces()
    workspace_index_module.list_workspaces()

    assert "$runtime.webspace_id" not in {row.workspace_id for row in rows}
    assert warnings == [
        (
            "ignoring unresolved workspace catalog row workspace_id=%r",
            "$runtime.webspace_id",
        )
    ]


def test_list_workspaces_dedupes_legacy_default_workspace_row(monkeypatch) -> None:
    monkeypatch.setattr(workspace_index_module, "default_webspace_id", lambda: "desktop")
    ctx = get_ctx()
    ensure_workspace("desktop")
    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO y_workspaces(
                workspace_id, path, created_at, display_name,
                kind, home_scenario, source_mode, owner_scope, profile_scope, device_binding, ui_overlay_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "default",
                "state/ystores/default.sqlite3",
                1,
                "default",
                "workspace",
                "web_desktop",
                "workspace",
                None,
                None,
                None,
                None,
            ),
        )
        con.commit()

    rows = workspace_index_module.list_workspaces()
    ids = [row.workspace_id for row in rows]

    assert ids.count("desktop") == 1
    assert "default" not in ids


def test_set_workspace_manifest_emits_workspace_event(monkeypatch) -> None:
    workspace_id = "manifest-event-space"
    events: list[tuple[str, dict[str, object], str]] = []
    monkeypatch.setattr(
        workspace_index_module,
        "emit",
        lambda bus, topic, payload, source: events.append((topic, dict(payload), source)),
    )

    ensure_workspace(workspace_id)
    events.clear()

    set_workspace_manifest(
        workspace_id,
        display_name="Event Space",
        home_scenario="prompt_engineer_scenario",
        device_binding="tablet-1",
    )

    assert events == [
        (
            "workspace.manifest.changed",
            {
                "workspace_id": workspace_id,
                "display_name": "Event Space",
                "kind": "workspace",
                "home_scenario": "prompt_engineer_scenario",
                "source_mode": "workspace",
                "owner_scope": None,
                "profile_scope": None,
                "device_binding": "tablet-1",
                "catalog_version": workspace_index_module.workspace_catalog_version(),
            },
            "workspaces.index",
        )
    ]


def test_normalize_workspaces_backfills_manifest_defaults() -> None:
    legacy_id = "legacy-normalize-space"
    ctx = get_ctx()

    with ctx.sql.connect() as con:
        workspace_index_module._ensure_schema(con)
        con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", (legacy_id,))
        con.execute(
            "INSERT INTO y_workspaces(workspace_id, path, created_at, display_name) VALUES(?,?,?,?)",
            (legacy_id, "state/ystores/legacy-normalize-space.sqlite3", 654321, "DEV: Normalize Me"),
        )
        con.commit()

    updated = normalize_workspaces()

    assert updated >= 1
    row = get_workspace(legacy_id)
    assert row is not None
    assert row.kind == "dev"
    assert row.source_mode == "dev"


def test_workspace_desktop_overlay_roundtrip() -> None:
    webspace_id = "phase5-overlay-roundtrip"
    ensure_workspace(webspace_id)

    set_workspace_installed_overlay(
        webspace_id,
        {"apps": ["scenario:prompt_engineer_scenario", "scenario:prompt_engineer_scenario"], "widgets": ["weather"]},
    )
    set_workspace_pinned_widgets_overlay(
        webspace_id,
        [{"id": "infra-status", "type": "visual.metricTile"}, {"id": "infra-status", "type": "visual.metricTile"}],
    )
    set_workspace_topbar_overlay(
        webspace_id,
        [{"id": "home", "label": "Home"}, {"id": "home", "label": "Home"}],
    )
    set_workspace_page_schema_overlay(
        webspace_id,
        {"id": "desktop", "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]}, "widgets": []},
    )
    set_workspace_icon_order_overlay(webspace_id, ["scenario:prompt_engineer_scenario"])
    set_workspace_widget_order_overlay(webspace_id, ["weather"])
    set_workspace_hidden_sections_overlay(webspace_id, ["node:member-01", "node:member-01"])

    row = get_workspace(webspace_id)
    assert row is not None
    assert row.has_ui_overlay is True
    assert has_workspace_overlay(webspace_id) is True
    assert get_workspace_desktop_overlay(webspace_id) == {
        "installed": {
            "apps": ["scenario:prompt_engineer_scenario"],
            "widgets": ["weather"],
            "removedApps": [],
            "removedWidgets": [],
        },
        "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
        "iconOrder": ["scenario:prompt_engineer_scenario"],
        "widgetOrder": ["weather"],
        "hiddenSections": ["node:member-01"],
    }
    assert get_workspace_overlay(webspace_id) == {
        "desktop": {
            "installed": {
                "apps": ["scenario:prompt_engineer_scenario"],
                "widgets": ["weather"],
                "removedApps": [],
                "removedWidgets": [],
            },
            "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
            "iconOrder": ["scenario:prompt_engineer_scenario"],
            "widgetOrder": ["weather"],
            "hiddenSections": ["node:member-01"],
        }
    }
    assert get_workspace_installed_overlay(webspace_id) == {
        "apps": ["scenario:prompt_engineer_scenario"],
        "widgets": ["weather"],
        "removedApps": [],
        "removedWidgets": [],
    }
    assert get_workspace_pinned_widgets_overlay(webspace_id) == [
        {"id": "infra-status", "type": "visual.metricTile"}
    ]
    assert get_workspace_topbar_overlay(webspace_id) == []
    assert get_workspace_page_schema_overlay(webspace_id) == {}


def test_web_desktop_service_ignores_legacy_yjs_installed_without_overlay(monkeypatch) -> None:
    webspace_id = "phase5-legacy-installed"
    ensure_workspace(webspace_id)
    fake_state = {
        "data": _FakeMap(
            {
                "installed": {
                    "apps": ["legacy-app"],
                    "widgets": ["legacy-widget"],
                }
            }
        )
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    service = desktop_module.WebDesktopService()
    installed = service.get_installed(webspace_id)

    assert installed.to_dict() == {
        "apps": [],
        "widgets": [],
        "removedApps": [],
        "removedWidgets": [],
    }
    assert get_workspace_installed_overlay(webspace_id) == {
        "apps": [],
        "widgets": [],
        "removedApps": [],
        "removedWidgets": [],
    }


def test_web_desktop_service_set_pinned_widgets_updates_overlay_and_live_doc(monkeypatch) -> None:
    webspace_id = "phase5-pinned-widgets"
    ensure_workspace(webspace_id)
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {"topbar": []}}}),
        "data": _FakeMap({"desktop": {}}),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    service = desktop_module.WebDesktopService()
    service.set_pinned_widgets(
        [{"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}],
        webspace_id,
    )

    assert get_workspace_pinned_widgets_overlay(webspace_id) == [
        {"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}
    ]
    assert fake_state["ui"]["application"]["desktop"]["pinnedWidgets"] == [
        {"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}
    ]
    assert fake_state["data"]["desktop"]["pinnedWidgets"] == [
        {"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}
    ]


def test_web_desktop_live_home_mutation_does_not_schedule_duplicate_detached_write(
    monkeypatch,
) -> None:
    webspace_id = "phase5-live-home-single-writer"
    ensure_workspace(webspace_id)
    mutations: list[list[str]] = []

    def apply_live(_webspace_id, mutator, **_kwargs):
        state = {"data": _FakeMap({"desktop": {}}), "ui": _FakeMap({})}
        doc = _FakeDoc(state)
        with doc.begin_transaction() as txn:
            mutator(doc, txn)
        mutations.append(list(state["data"]["desktop"].get("pinnedApplications", [])))
        mutations.append(list(state["data"]["desktop"].get("iconOrder", [])))
        return True

    monkeypatch.setattr(desktop_module, "mutate_live_room", apply_live)
    monkeypatch.setattr(
        desktop_module.asyncio,
        "get_running_loop",
        lambda: (_ for _ in ()).throw(
            AssertionError("detached fallback must not run after live-room acceptance")
        ),
    )

    service = desktop_module.WebDesktopService()
    service.set_pinned_applications_with_live_room(
        ["subscription_status_app"], webspace_id
    )
    service.set_icon_order_with_live_room(["subscription_status_app"], webspace_id)

    assert get_workspace_pinned_applications_overlay(webspace_id) == [
        "subscription_status_app"
    ]
    assert get_workspace_icon_order_overlay(webspace_id) == [
        "subscription_status_app"
    ]
    assert mutations == [
        ["subscription_status_app"],
        [],
        [],
        ["subscription_status_app"],
    ]


def test_web_desktop_service_set_hidden_sections_updates_overlay_and_live_doc(monkeypatch) -> None:
    webspace_id = "phase5-hidden-sections"
    ensure_workspace(webspace_id)
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {"topbar": []}}}),
        "data": _FakeMap({"desktop": {}}),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    service = desktop_module.WebDesktopService()
    service.set_hidden_sections(["node:member-01", "node:member-01"], webspace_id)

    assert get_workspace_hidden_sections_overlay(webspace_id) == ["node:member-01"]
    assert fake_state["data"]["desktop"]["hiddenSections"] == ["node:member-01"]


def test_web_desktop_service_get_snapshot_returns_overlay_state(monkeypatch) -> None:
    webspace_id = "phase5-desktop-snapshot"
    ensure_workspace(webspace_id)
    set_workspace_installed_overlay(
        webspace_id,
        {"apps": ["scenario:prompt_engineer_scenario"], "widgets": ["weather"]},
    )
    set_workspace_pinned_widgets_overlay(
        webspace_id,
        [{"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}],
    )
    set_workspace_topbar_overlay(
        webspace_id,
        [{"id": "home", "label": "Home"}],
    )
    set_workspace_page_schema_overlay(
        webspace_id,
        {"id": "desktop", "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]}, "widgets": []},
    )
    set_workspace_icon_order_overlay(webspace_id, ["scenario:prompt_engineer_scenario"])
    set_workspace_widget_order_overlay(webspace_id, ["weather"])
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap({"desktop": {}, "installed": {}}),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    snapshot = desktop_module.WebDesktopService().get_snapshot(webspace_id)

    assert snapshot.to_dict() == {
        "installed": {
            "apps": ["scenario:prompt_engineer_scenario"],
            "widgets": ["weather"],
            "removedApps": [],
            "removedWidgets": [],
        },
        "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}],
        "pinnedApplications": ["scenario:prompt_engineer_scenario"],
        "topbar": [],
        "pageSchema": {},
        "iconOrder": ["scenario:prompt_engineer_scenario"],
        "widgetOrder": ["weather"],
        "hiddenSections": [],
    }


def test_web_desktop_service_explicit_overlay_wins_over_stale_slot_snapshot(
    monkeypatch,
) -> None:
    webspace_id = "phase5-slot-transition-overlay"
    ensure_workspace(webspace_id)
    set_workspace_installed_overlay(
        webspace_id,
        {
            "apps": ["scenario:applications", "subscription_status_app"],
            "widgets": [],
        },
    )
    set_workspace_pinned_applications_overlay(
        webspace_id,
        ["scenario:applications", "subscription_status_app"],
    )
    set_workspace_icon_order_overlay(
        webspace_id,
        ["subscription_status_app", "scenario:applications"],
    )
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap(
            {
                "desktop": {
                    "pinnedApplications": ["scenario:applications"],
                    "iconOrder": ["scenario:applications"],
                },
                "installed": {
                    "apps": ["scenario:applications"],
                    "widgets": [],
                },
            }
        ),
    }
    monkeypatch.setattr(
        desktop_module,
        "get_ydoc",
        lambda _webspace_id: _FakeSyncDoc(fake_state),
    )

    snapshot = desktop_module.WebDesktopService().get_snapshot(webspace_id)

    assert snapshot.pinned_applications == [
        "scenario:applications",
        "subscription_status_app",
    ]
    assert snapshot.icon_order == [
        "subscription_status_app",
        "scenario:applications",
    ]
    assert snapshot.installed.apps == [
        "scenario:applications",
        "subscription_status_app",
    ]


def test_web_desktop_service_get_snapshot_clones_yjs_map_like_materialized_state(monkeypatch) -> None:
    webspace_id = "phase5-yjs-map-like-desktop-snapshot"
    ensure_workspace(webspace_id)
    fake_state = {
        "ui": _FakeMap(
            {
                "application": _FakeYJson(
                    {
                        "desktop": {
                            "topbar": [{"id": "home", "label": "Home"}],
                            "pageSchema": {
                                "id": "todo-list",
                                "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                                "widgets": [{"id": "prototype-form", "type": "form", "area": "main"}],
                            },
                        }
                    }
                )
            }
        ),
        "data": _FakeMap(
            {
                "catalog": _FakeYJson(
                    {
                        "widgets": [
                            {
                                "id": "weather",
                                "type": "visual.metricTile",
                                "dataSource": {"kind": "y", "path": "data/weather/current"},
                            }
                        ]
                    }
                ),
                "installed": _FakeYJson(
                    {
                        "apps": ["weather_app"],
                        "widgets": ["weather"],
                    }
                ),
                "desktop": _FakeYJson(
                    {
                        "pinnedWidgets": [{"id": "weather", "type": "legacy"}],
                        "iconOrder": ["weather_app"],
                        "widgetOrder": ["weather"],
                        "hiddenSections": ["node:member-01"],
                    }
                ),
            }
        ),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    snapshot = desktop_module.WebDesktopService().get_snapshot(webspace_id)

    assert snapshot.installed.apps == ["weather_app"]
    assert snapshot.installed.widgets == ["weather"]
    assert snapshot.page_schema["id"] == "todo-list"
    assert snapshot.page_schema["widgets"][0]["id"] == "prototype-form"
    assert snapshot.pinned_widgets[0]["type"] == "visual.metricTile"
    assert snapshot.pinned_applications == ["weather_app"]
    assert snapshot.pinned_widgets[0]["dataSource"]["path"] == "data/weather/current"
    assert snapshot.icon_order == ["weather_app"]
    assert snapshot.widget_order == ["weather"]
    assert snapshot.hidden_sections == ["node:member-01"]


def test_web_desktop_service_refreshes_stale_pinned_widget_runtime_fields(monkeypatch) -> None:
    webspace_id = "phase5-pinned-widget-runtime-fields"
    ensure_workspace(webspace_id)
    stale_pin = {
        "id": "node:member-01:weather",
        "type": "visual.metricTile",
        "dataSource": {"kind": "y", "path": "data/weather/current"},
        "actions": [{"type": "openModal", "params": {"modalId": "weather_modal"}}],
    }
    fresh_catalog = {
        "id": "node:member-01:weather",
        "type": "visual.metricTile",
        "dataSource": {"kind": "y", "path": "data/nodes/member-01/weather/current"},
        "actions": [{"type": "openModal", "params": {"modalId": "node:member-01:weather_modal"}}],
    }
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap(
            {
                "desktop": {"pinnedWidgets": [stale_pin]},
                "installed": {},
                "catalog": {"widgets": [fresh_catalog]},
            }
        ),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    snapshot = desktop_module.WebDesktopService().get_snapshot(webspace_id)

    assert snapshot.pinned_widgets[0]["dataSource"]["path"] == "data/nodes/member-01/weather/current"
    assert snapshot.pinned_widgets[0]["actions"][0]["params"]["modalId"] == "node:member-01:weather_modal"


def test_web_desktop_service_get_snapshot_async_prefers_read_only_live_doc(monkeypatch) -> None:
    webspace_id = "phase5-desktop-snapshot-async"
    ensure_workspace(webspace_id)
    set_workspace_installed_overlay(
        webspace_id,
        {"apps": ["scenario:prompt_engineer_scenario"], "widgets": ["weather"]},
    )
    set_workspace_pinned_widgets_overlay(
        webspace_id,
        [{"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}],
    )
    set_workspace_icon_order_overlay(webspace_id, ["scenario:prompt_engineer_scenario"])
    set_workspace_widget_order_overlay(webspace_id, ["weather"])
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap({"desktop": {}, "installed": {}}),
    }

    monkeypatch.setattr(
        desktop_module,
        "async_get_ydoc",
        lambda _webspace_id: (_ for _ in ()).throw(AssertionError("async_get_ydoc should not be used for read-only snapshots")),
    )
    monkeypatch.setattr(desktop_module, "async_read_ydoc", lambda _webspace_id: _FakeAsyncDoc(fake_state))

    snapshot = asyncio.run(desktop_module.WebDesktopService().get_snapshot_async(webspace_id))

    assert snapshot.to_dict() == {
        "installed": {
            "apps": ["scenario:prompt_engineer_scenario"],
            "widgets": ["weather"],
            "removedApps": [],
            "removedWidgets": [],
        },
        "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile", "title": "Infra"}],
        "pinnedApplications": ["scenario:prompt_engineer_scenario"],
        "topbar": [],
        "pageSchema": {},
        "iconOrder": ["scenario:prompt_engineer_scenario"],
        "widgetOrder": ["weather"],
        "hiddenSections": [],
    }


def test_web_desktop_service_set_snapshot_updates_overlay_and_live_doc(monkeypatch) -> None:
    webspace_id = "phase5-shell-snapshot"
    ensure_workspace(webspace_id)
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap({"desktop": {}, "installed": {}}),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    snapshot = desktop_module.WebDesktopSnapshot(
        installed=desktop_module.WebDesktopInstalled(apps=["scenario:web_desktop"], widgets=["weather"]),
        pinned_widgets=[{"id": "infra-status", "type": "visual.metricTile"}],
        pinned_applications=["scenario:web_desktop"],
        topbar=[{"id": "home", "label": "Home"}],
        page_schema={
            "id": "desktop",
            "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
            "widgets": [{"id": "desktop-widgets", "type": "desktop.widgets", "area": "main"}],
        },
        icon_order=["scenario:web_desktop"],
        widget_order=["weather"],
    )

    desktop_module.WebDesktopService().set_snapshot(snapshot, webspace_id)

    assert get_workspace_topbar_overlay(webspace_id) == []
    assert get_workspace_page_schema_overlay(webspace_id) == {}
    assert get_workspace_hidden_sections_overlay(webspace_id) == []
    assert get_workspace_pinned_applications_overlay(webspace_id) == ["scenario:web_desktop"]
    assert get_workspace_icon_order_overlay(webspace_id) == ["scenario:web_desktop"]
    assert get_workspace_widget_order_overlay(webspace_id) == ["weather"]
    assert fake_state["ui"]["application"]["desktop"]["topbar"] == [{"id": "home", "label": "Home"}]
    assert fake_state["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["id"] == "desktop-widgets"
    assert fake_state["data"]["desktop"]["topbar"] == [{"id": "home", "label": "Home"}]
    assert fake_state["data"]["desktop"]["pageSchema"]["widgets"][0]["id"] == "desktop-widgets"
    assert fake_state["data"]["desktop"]["iconOrder"] == ["scenario:web_desktop"]
    assert fake_state["data"]["desktop"]["widgetOrder"] == ["weather"]
    assert fake_state["data"]["desktop"]["pinnedApplications"] == ["scenario:web_desktop"]


def test_web_desktop_service_preserves_explicit_empty_pinned_applications(monkeypatch) -> None:
    webspace_id = "phase5-empty-pinned-applications"
    ensure_workspace(webspace_id)
    set_workspace_installed_overlay(webspace_id, {"apps": ["scenario:applications"]})
    set_workspace_pinned_applications_overlay(webspace_id, [])
    fake_state = {
        "ui": _FakeMap({"application": {"desktop": {}}}),
        "data": _FakeMap({"desktop": {}, "installed": {}}),
    }
    monkeypatch.setattr(desktop_module, "get_ydoc", lambda _webspace_id: _FakeSyncDoc(fake_state))

    snapshot = desktop_module.WebDesktopService().get_snapshot(webspace_id)

    assert snapshot.installed.apps == ["scenario:applications"]
    assert snapshot.pinned_applications == []


def test_web_desktop_service_install_pins_and_uninstall_unpins_application(monkeypatch) -> None:
    service = desktop_module.WebDesktopService()
    snapshot = desktop_module.WebDesktopSnapshot(
        installed=desktop_module.WebDesktopInstalled(
            apps=["scenario:applications"], widgets=[]
        ),
        pinned_widgets=[],
        topbar=[],
        page_schema={},
        pinned_applications=["scenario:applications"],
        icon_order=["scenario:applications"],
    )
    pinned_updates: list[list[str]] = []
    installed_updates: list[list[str]] = []
    order_updates: list[list[str]] = []
    monkeypatch.setattr(service, "get_snapshot", lambda _webspace: snapshot)
    monkeypatch.setattr(
        service,
        "set_pinned_applications",
        lambda items, _webspace: pinned_updates.append(list(items)),
    )
    monkeypatch.setattr(
        service,
        "set_installed",
        lambda installed, _webspace: installed_updates.append(list(installed.apps)),
    )
    monkeypatch.setattr(
        service,
        "set_icon_order",
        lambda items, _webspace: order_updates.append(list(items)),
    )

    service.toggle_install("app", "scenario:applications", "desktop")

    assert pinned_updates == [[]]
    assert installed_updates == [[]]
    assert order_updates == [[]]

    snapshot.installed = desktop_module.WebDesktopInstalled(apps=[], widgets=[])
    snapshot.pinned_applications = []
    snapshot.icon_order = []
    service.toggle_install("app", "scenario:users_access", "desktop")

    assert pinned_updates[-1] == ["scenario:users_access"]
    assert installed_updates[-1] == ["scenario:users_access"]
