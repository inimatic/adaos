from __future__ import annotations

import asyncio
import gc
import threading

import pytest
import y_py as Y
from ypy_websocket.ystore import YDocNotFound

from adaos.services.yjs import bootstrap as bootstrap_module
from adaos.services.yjs.webspace import default_webspace_id


@pytest.fixture(autouse=True)
def _collect_thread_affine_documents_on_test_thread():
    yield
    gc.collect()


class _FakeStore:
    def __init__(self, apply_state=None, *, incremental_write_ok: bool = True) -> None:
        self._apply_state = apply_state
        self._incremental_write_ok = incremental_write_ok
        self.start_calls = 0
        self.apply_updates_calls = 0
        self.encode_calls = 0
        self.write_calls = 0
        self.write_kinds: list[str] = []
        self.write_notify: list[bool] = []
        self.encoded_state: dict[str, object] | None = None
        self._stored_doc = Y.YDoc()
        self._stored_doc_initialized = False

    def _ensure_stored_doc_initialized(self) -> None:
        if self._stored_doc_initialized:
            return
        if callable(self._apply_state):
            self._apply_state(self._stored_doc)
        self._stored_doc_initialized = True

    async def start(self) -> None:
        self.start_calls += 1

    async def apply_updates(self, ydoc: Y.YDoc) -> None:
        self.apply_updates_calls += 1
        self._ensure_stored_doc_initialized()
        update = Y.encode_state_as_update(self._stored_doc)
        if update:
            Y.apply_update(ydoc, update)

    def _capture_state(self, ydoc: Y.YDoc) -> dict[str, object]:
        ui_map = ydoc.get_map("ui")
        data_map = ydoc.get_map("data")
        registry_map = ydoc.get_map("registry")
        runtime_map = ydoc.get_map("runtime")
        return {
            "current_scenario": ui_map.get("current_scenario"),
            "ui_application": ui_map.get("application"),
            "ui_scenarios": ui_map.get("scenarios"),
            "data_catalog": data_map.get("catalog"),
            "data_installed": data_map.get("installed"),
            "data_scenarios": data_map.get("scenarios"),
            "registry_merged": registry_map.get("merged"),
            "registry_scenarios": registry_map.get("scenarios"),
            "runtime_environment": runtime_map.get("environment"),
            "runtime_bootstrap": runtime_map.get("bootstrap"),
        }

    async def write_update(self, update: bytes, *, update_kind: str = "raw", notify: bool = True) -> bool:
        self.write_calls += 1
        self.write_kinds.append(update_kind)
        self.write_notify.append(bool(notify))
        if not self._incremental_write_ok:
            raise RuntimeError("incremental write unavailable")
        self._ensure_stored_doc_initialized()
        if update:
            Y.apply_update(self._stored_doc, update)
        self.encoded_state = self._capture_state(self._stored_doc)
        return True

    async def encode_state_as_update(self, ydoc: Y.YDoc) -> None:
        self.encode_calls += 1
        self._stored_doc = ydoc
        self._stored_doc_initialized = True
        self.encoded_state = self._capture_state(ydoc)


def test_bootstrap_exception_logs_do_not_retain_native_traceback_frames(monkeypatch):
    class FailingManager:
        async def sync_to_yjs_async(self, *args, **kwargs):
            raise RuntimeError("controlled bootstrap failure")

    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: FailingManager())
    captured = []
    # Attach at dispatch, before queue preparation. The configured AdaOS logger
    # deliberately does not propagate to pytest's root capture handler.
    monkeypatch.setattr(bootstrap_module._log, "handle", captured.append)
    store = _FakeStore()
    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="native-log-test",
            default_scenario_id="missing-scenario",
        )
    )
    records = [
        record
        for record in captured
        if record.name == "adaos.yjs.bootstrap"
        and "scenario-based seed failed" in record.getMessage()
    ]
    assert len(records) == 1
    record = records[0]
    assert result["scenario_seed_error"] == "RuntimeError: controlled bootstrap failure"
    assert record.exc_info is None
    assert record.args == ()
    assert record.adaos_exception["type"] == "RuntimeError"
    assert record.adaos_exception["frames"][-1]["function"] == "sync_to_yjs_async"


def test_bootstrap_propagates_apply_updates_cancellation(monkeypatch) -> None:
    class _CancelledStore(_FakeStore):
        async def apply_updates(self, ydoc: Y.YDoc) -> None:  # noqa: ARG002
            self.apply_updates_calls += 1
            raise asyncio.CancelledError()

    class _UnexpectedManager:
        def project_scenario_to_doc(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise AssertionError("cancelled bootstrap must not project scenario data")

        async def sync_to_yjs_async(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise AssertionError("cancelled bootstrap must not sync scenario data")

    store = _CancelledStore()
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _UnexpectedManager())

    try:
        asyncio.run(
            bootstrap_module.ensure_webspace_seeded_from_scenario(
                store,
                webspace_id="desktop",
                default_scenario_id="web_desktop",
            )
        )
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("CancelledError should propagate to the room bootstrap timeout")

    assert store.start_calls == 1
    assert store.apply_updates_calls == 1
    assert store.write_calls == 0
    assert store.encode_calls == 0


def test_bootstrap_does_not_discard_checkpoint_when_validation_is_deferred(monkeypatch) -> None:
    from adaos.services.yjs.store import YStoreSnapshotValidationDeferred

    class _DeferredStore(_FakeStore):
        async def apply_updates(self, ydoc):
            raise YStoreSnapshotValidationDeferred("ystore_snapshot_validation_deferred:timeout")

        async def discard_corrupt_state(self, **_kwargs):
            pytest.fail("an inconclusive validation must retain its checkpoint")

    store = _DeferredStore()
    store._stored_doc = None
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: object())
    with pytest.raises(YStoreSnapshotValidationDeferred):
        asyncio.run(bootstrap_module.ensure_webspace_seeded_from_scenario(store, webspace_id="desktop", default_scenario_id="web_desktop"))
    assert store.write_calls == 0
    assert store.encode_calls == 0


def test_bootstrap_load_only_does_not_project(monkeypatch) -> None:
    store = _FakeStore()

    def _unexpected_manager():
        raise AssertionError("load-only bootstrap must not resolve a scenario")

    monkeypatch.setattr(bootstrap_module, "_scenario_manager", _unexpected_manager)

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="desktop-dev",
            default_scenario_id="todo_list",
            space="dev",
            ydoc=Y.YDoc(),
            prefer_default_scenario=True,
            seed_if_missing=False,
        )
    )

    assert result["mode"] == "loaded_for_materialized_payload"
    assert result["materialization_required"] is True
    assert result["seed_if_missing"] is False
    assert store.apply_updates_calls == 1


def test_bootstrap_preserves_materialization_metadata_from_persisted_state(monkeypatch) -> None:
    def _apply_state(ydoc: Y.YDoc) -> None:
        with ydoc.begin_transaction() as txn:
            ui_map = ydoc.get_map("ui")
            data_map = ydoc.get_map("data")
            runtime_map = ydoc.get_map("runtime")
            ui_map.set(txn, "current_scenario", "web_desktop")
            ui_map.set(
                txn,
                "application",
                {
                    "desktop": {"pageSchema": {"id": "desktop"}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            )
            data_map.set(txn, "catalog", {"apps": [], "widgets": []})
            runtime_map.set(
                txn,
                "environment",
                {
                    "envType": "stale",
                    "materialization": {
                        "scenario_id": "web_desktop",
                        "required_branches": ["ui.application", "data.catalog"],
                    },
                },
            )

    store = _FakeStore(apply_state=_apply_state)
    monkeypatch.setattr(
        bootstrap_module,
        "runtime_environment_payload",
        lambda: {"envType": "dev", "mode": "dev", "debug": True, "source": "test"},
    )

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="desktop",
            default_scenario_id="web_desktop",
            ydoc=Y.YDoc(),
        )
    )

    assert result["mode"] == "already_seeded_runtime_refreshed"
    assert store.encoded_state is not None
    environment = dict(store.encoded_state["runtime_environment"] or {})
    assert environment["envType"] == "dev"
    assert environment["materialization"] == {
        "scenario_id": "web_desktop",
        "required_branches": ["ui.application", "data.catalog"],
    }


def test_bootstrap_trusts_matching_ready_marker_without_reprojection(monkeypatch) -> None:
    def _apply_state(ydoc: Y.YDoc) -> None:
        required = ["ui.application", "data.catalog", "registry.merged"]
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("ui").set(txn, "current_scenario", "builder")
            ydoc.get_map("ui").set(txn, "application", {"large": "branch-is-not-decoded"})
            ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
            ydoc.get_map("registry").set(txn, "merged", {})
            ydoc.get_map("runtime").set(
                txn,
                "environment",
                {
                    "envType": "dev",
                    "mode": "dev",
                    "debug": True,
                    "source": "test",
                    "materialization": {"scenario_id": "builder", "required_branches": required},
                },
            )
            ydoc.get_map("runtime").set(
                txn,
                bootstrap_module.BOOTSTRAP_RUNTIME_KEY,
                {"scenario_id": "builder", "state": "ready", "ready": True},
            )

    class _UnexpectedManager:
        async def sync_to_yjs_async(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise AssertionError("matching ready snapshot must not be projected")

    store = _FakeStore(apply_state=_apply_state)
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _UnexpectedManager())
    monkeypatch.setattr(
        bootstrap_module,
        "runtime_environment_payload",
        lambda: {"envType": "dev", "mode": "dev", "debug": True, "source": "test"},
    )

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="dev1",
            default_scenario_id="builder",
            ydoc=Y.YDoc(),
            prefer_default_scenario=True,
        )
    )

    assert result["mode"] == "persisted_effective_state"
    assert result["persisted_effective_state_ready"] is True
    # Matching legacy snapshots are reused, with one bounded migration diff
    # that copies the materialization proof into its server-owned register.
    assert result["persisted_via"] == "diff"
    assert store.write_calls == 1


def test_bootstrap_trusts_nested_required_paths_from_ready_marker(monkeypatch) -> None:
    def _apply_state(ydoc: Y.YDoc) -> None:
        required = [
            "ui.application",
            "ui.application.desktop.pageSchema",
            "data.catalog",
        ]
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
            ydoc.get_map("ui").set(txn, "application", {"desktop": {"pageSchema": {}}})
            ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
            ydoc.get_map("runtime").set(
                txn,
                "environment",
                {"materialization": {"scenario_id": "web_desktop", "required_branches": required}},
            )
            ydoc.get_map("runtime").set(
                txn,
                bootstrap_module.BOOTSTRAP_RUNTIME_KEY,
                {"scenario_id": "web_desktop", "state": "ready", "ready": True},
            )

    store = _FakeStore(apply_state=_apply_state)
    monkeypatch.setattr(bootstrap_module, "runtime_environment_payload", lambda: {})

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="desktop",
            default_scenario_id="web_desktop",
            ydoc=Y.YDoc(),
        )
    )

    assert result["mode"] == "persisted_effective_state"
    assert result["persisted_effective_state_ready"] is True
    assert store.write_calls == 1


def test_bootstrap_reuses_native_application_checkpoint_with_a_stale_environment(monkeypatch) -> None:
    from adaos.services.yjs.scenario_projection import commit_projection, open_projection, write_projection_branch

    scenario = "selected-app"
    materialization = {
        "scenario_id": scenario,
        "generation": "committed-generation",
        "navigation_id": "nav:committed",
        "payload_hash": "current-projection",
        "complete": True,
        "required_branches": ["ui.application", "data.catalog"],
        "identity": {"application_id": "selected-app", "application_release_digest": "sha256:" + "a" * 64},
    }

    def apply_state(doc: Y.YDoc) -> None:
        ui = doc.get_map("ui")
        runtime = doc.get_map("runtime")
        with doc.begin_transaction() as txn:
            ui.set(txn, "current_scenario", scenario)
            projections, node = open_projection(ui, txn, scenario, "workspace")
            write_projection_branch(node, txn, "ui.application", {"desktop": {"pageSchema": {}}})
            write_projection_branch(node, txn, "data.catalog", {"apps": [], "widgets": []})
            commit_projection(doc, txn, scenario, projections, node, materialization["payload_hash"])
            runtime.set(txn, "materialization", Y.YMap({
                **materialization,
                "required_branches": Y.YArray(materialization["required_branches"]),
                "identity": Y.YMap(materialization["identity"]),
            }))
            runtime.set(txn, "environment", Y.YMap({
                "mode": "prod", "materialization": {**materialization, "generation": "stale-generation"},
            }))
            runtime.set(txn, bootstrap_module.BOOTSTRAP_RUNTIME_KEY, Y.YMap({
                "scenario_id": scenario, "state": "ready", "ready": True,
            }))

    def no_rebuild():
        pytest.fail("a qualifying native checkpoint must not reseed the scenario")

    store = _FakeStore(apply_state=apply_state)
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", no_rebuild)
    monkeypatch.setattr(bootstrap_module, "runtime_environment_payload", lambda: {"mode": "prod"})
    doc = Y.YDoc()
    result = asyncio.run(bootstrap_module.ensure_webspace_seeded_from_scenario(
        store, webspace_id="desktop", default_scenario_id=scenario, ydoc=doc,
    ))

    assert result["mode"] == "persisted_effective_state"
    assert result["persisted_effective_state_ready"] is True
    assert store.write_calls == 1
    runtime = doc.get_map("runtime")
    assert isinstance(runtime.get("materialization"), Y.YMap)
    assert runtime.get("materialization").get("generation") == "committed-generation"
    assert runtime.get("environment").get("materialization") == materialization


def test_persisted_effective_state_status_reports_bounded_rejection_reason() -> None:
    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {
                "materialization": {
                    "scenario_id": "web_desktop",
                    "required_branches": ["ui.application"],
                }
            },
        )
        ydoc.get_map("runtime").set(
            txn,
            bootstrap_module.BOOTSTRAP_RUNTIME_KEY,
            {
                "scenario_id": "web_desktop",
                "ready": True,
                "stage": "detached_materialization_commit",
            },
        )

    ready, reason, details = bootstrap_module._persisted_effective_state_status(
        ydoc,
        scenario_id="web_desktop",
    )

    assert ready is False
    assert reason == "missing_required_branch"
    assert details["missing_required_branch"] == "ui.application"
    assert details["bootstrap_stage"] == "detached_materialization_commit"


def test_bootstrap_restores_materialization_from_server_owned_register() -> None:
    """A stale browser environment must not turn every cold open into a rebuild."""

    ydoc = Y.YDoc()
    required = ["ui.application", "data.catalog"]
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
        ydoc.get_map("ui").set(txn, "application", {"desktop": {}})
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {
                "mode": "dev",
                "materialization": {
                    "scenario_id": "web_desktop",
                    "required_branches": required,
                },
            },
        )

    assert bootstrap_module.write_runtime_bootstrap_state(
        ydoc,
        webspace_id="desktop",
        scenario_id="web_desktop",
        state="ready",
        stage="room_bootstrap_ready",
        ready=True,
    ) is True
    canonical = ydoc.get_map("runtime").get("materialization")
    assert canonical["scenario_id"] == "web_desktop"

    # A reconnecting browser may restore an older environment for the same
    # scenario while the server-owned generation remains current.
    with ydoc.begin_transaction() as txn:
        runtime = ydoc.get_map("runtime")
        runtime.set(txn, "environment", {"mode": "dev", "materialization": {
            **canonical, "generation": "stale-generation",
        }})
    bootstrap_module.write_runtime_bootstrap_state(
        ydoc, webspace_id="desktop", scenario_id="web_desktop", state="ready",
        stage="room_bootstrap_ready", ready=True,
    )
    assert ydoc.get_map("runtime").get("materialization") == canonical

    assert bootstrap_module._project_runtime_environment(ydoc) is True
    restored = ydoc.get_map("runtime").get("environment")
    assert restored["materialization"] == canonical
    ready, reason, _details = bootstrap_module._persisted_effective_state_status(
        ydoc,
        scenario_id="web_desktop",
    )
    assert ready is True
    assert reason == "ready"


def test_bootstrap_empty_store_preserves_provided_doc_without_corruption_recovery(monkeypatch) -> None:
    class _EmptyStore(_FakeStore):
        async def apply_updates(self, ydoc: Y.YDoc) -> None:
            self.apply_updates_calls += 1
            raise YDocNotFound

        async def discard_corrupt_state(self, **kwargs):
            raise AssertionError("A new empty store must never be discarded")

    class _ProjectingManager:
        def project_scenario_to_doc(self, ydoc: Y.YDoc, scenario_id: str, *, space: str = "workspace") -> None:
            # A local class has a cyclic MRO. Capturing the native document in
            # this method would keep it alive until arbitrary-thread cyclic GC.
            # The caller retains the document, so its integer identity is stable.
            assert id(ydoc) == provided_doc_identity
            assert ydoc.get_map("private_test").get("owner_marker") == "preserved"
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "current_scenario", scenario_id)
                ydoc.get_map("ui").set(txn, "application", {
                    "desktop": {}, "modals": {"apps_catalog": {}, "widgets_catalog": {}}})
                ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})

    store = _EmptyStore()
    provided_doc = Y.YDoc()
    provided_doc_identity = id(provided_doc)
    with provided_doc.begin_transaction() as txn:
        provided_doc.get_map("private_test").set(txn, "owner_marker", "preserved")
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _ProjectingManager())
    result = asyncio.run(bootstrap_module.ensure_webspace_seeded_from_scenario(
        store, webspace_id="empty-owned-dev", default_scenario_id="todo_list",
        space="dev", ydoc=provided_doc, prefer_default_scenario=True))
    assert result["apply_updates_store_empty"] is True
    assert "apply_updates_error" not in result
    assert "apply_updates_discarded_partial_state" not in result
    assert "fresh_ydoc_required" not in result
    assert provided_doc.get_map("ui").get("current_scenario") == "todo_list"
    assert provided_doc.get_map("private_test").get("owner_marker") == "preserved"
    assert store.write_calls > 0


def test_empty_store_probe_releases_native_doc_before_foreign_collection(monkeypatch) -> None:
    with monkeypatch.context() as scoped:
        test_bootstrap_empty_store_preserves_provided_doc_without_corruption_recovery(scoped)
    worker = threading.Thread(target=gc.collect)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()


def test_bootstrap_requires_fresh_provided_doc_after_partial_apply_failure(monkeypatch) -> None:
    class _PanicAfterPartialApplyStore(_FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.discard_calls = 0

        async def apply_updates(self, ydoc: Y.YDoc) -> None:
            self.apply_updates_calls += 1
            with ydoc.begin_transaction() as txn:
                ui_map = ydoc.get_map("ui")
                data_map = ydoc.get_map("data")
                ui_map.set(txn, "current_scenario", "todo_list")
                ui_map.set(txn, "application", {"modals": {"apps_catalog": {}, "widgets_catalog": {}}})
                data_map.set(txn, "catalog", {"apps": [], "widgets": []})
            raise RuntimeError("Couldn't get item's parent")

        async def discard_corrupt_state(self, *, delete_snapshot: bool = True) -> dict[str, object]:
            self.discard_calls += 1
            return {"ok": True, "snapshot_deleted": bool(delete_snapshot)}

    class _ProjectingManager:
        def project_scenario_to_doc(self, ydoc: Y.YDoc, scenario_id: str, *, space: str = "workspace") -> None:
            with ydoc.begin_transaction() as txn:
                ui_map = ydoc.get_map("ui")
                data_map = ydoc.get_map("data")
                ui_map.set(txn, "current_scenario", scenario_id)
                ui_map.set(
                    txn,
                    "application",
                    {"desktop": {"pageSchema": {"id": "fresh-todo"}}, "modals": {"apps_catalog": {}, "widgets_catalog": {}}},
                )
                data_map.set(txn, "catalog", {"apps": [{"id": "fresh-app"}], "widgets": []})

    store = _PanicAfterPartialApplyStore()
    provided_doc = Y.YDoc()
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _ProjectingManager())

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="desktop-dev",
            default_scenario_id="todo_list",
            space="dev",
            ydoc=provided_doc,
            prefer_default_scenario=True,
        )
    )

    assert result["mode"] == "corrupt_replay_requires_fresh_doc"
    assert result["apply_updates_error"].startswith("RuntimeError:")
    assert result["apply_updates_discarded_partial_state"] is True
    assert result["fresh_ydoc_required"] is True
    assert result["apply_updates_corrupt_state_discard"] == {"ok": True, "snapshot_deleted": True}
    assert store.discard_calls == 1
    assert store.write_calls == 0


def test_bootstrap_seed_fallback_projects_compat_seed_without_effective_writes(monkeypatch) -> None:
    class _FailingManager:
        async def sync_to_yjs_async(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise FileNotFoundError("missing scenario payload")

    store = _FakeStore()

    monkeypatch.setattr(bootstrap_module, "_local_node_id", lambda: "node-1")
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _FailingManager())

    asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id=default_webspace_id(),
            default_scenario_id="web_desktop",
        )
    )

    assert store.start_calls == 1
    assert store.apply_updates_calls == 1
    assert store.write_calls == 2
    assert store.write_kinds == ["diff", "diff"]
    assert store.write_notify == [False, False]
    assert store.encode_calls == 0
    assert store.encoded_state is not None
    assert store.encoded_state["current_scenario"] == "web_desktop"
    assert store.encoded_state["ui_application"] is None
    assert store.encoded_state["data_catalog"] is None
    assert store.encoded_state["data_installed"] is None
    assert store.encoded_state["registry_merged"] is None
    runtime_bootstrap = dict(store.encoded_state["runtime_bootstrap"] or {})
    assert runtime_bootstrap["scenario_id"] == "web_desktop"
    assert runtime_bootstrap["state"] == "materializing"
    assert runtime_bootstrap["stage"] == "compatibility_fallback_projected"
    ui_scenarios = dict(store.encoded_state["ui_scenarios"] or {})
    data_scenarios = dict(store.encoded_state["data_scenarios"] or {})
    registry_scenarios = dict(store.encoded_state["registry_scenarios"] or {})
    assert ui_scenarios["node-1"]["web_desktop"]["application"]["desktop"]["pageSchema"]["id"] == "desktop"
    assert data_scenarios["node-1"]["web_desktop"]["catalog"]["apps"] == []
    assert registry_scenarios["node-1"]["web_desktop"] == {"widgets": [], "modals": []}


def test_bootstrap_reuses_projected_seed_without_scheduling_rebuild(monkeypatch) -> None:
    monkeypatch.setattr(bootstrap_module, "_local_node_id", lambda: "node-1")

    def _apply_state(ydoc: Y.YDoc) -> None:
        with ydoc.begin_transaction() as txn:
            ui_map = ydoc.get_map("ui")
            data_map = ydoc.get_map("data")
            registry_map = ydoc.get_map("registry")
            ui_map.set(txn, "current_scenario", "prompt_engineer_scenario")
            ui_map.set(
                txn,
                "scenarios",
                {
                    "node-1": {
                        "prompt_engineer_scenario": {
                            "application": {"desktop": {"pageSchema": {"id": "prompt-page"}}}
                        }
                    }
                },
            )
            data_map.set(
                txn,
                "scenarios",
                {
                    "node-1": {
                        "prompt_engineer_scenario": {"catalog": {"apps": [{"id": "prompt-app"}], "widgets": []}}
                    }
                },
            )
            registry_map.set(
                txn,
                "scenarios",
                {"node-1": {"prompt_engineer_scenario": {"modals": ["prompt-modal"], "widgets": []}}},
            )

    class _UnexpectedManager:
        async def sync_to_yjs_async(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise AssertionError("should not project scenario again when projected seed already exists")

    store = _FakeStore(apply_state=_apply_state)

    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _UnexpectedManager())

    asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id=default_webspace_id(),
            default_scenario_id="web_desktop",
        )
    )

    assert store.start_calls == 1
    assert store.apply_updates_calls == 1
    assert store.write_calls == 1
    assert store.encode_calls == 0
    assert store.encoded_state is not None
    runtime_bootstrap = dict(store.encoded_state["runtime_bootstrap"] or {})
    assert runtime_bootstrap["scenario_id"] == "prompt_engineer_scenario"
    assert runtime_bootstrap["state"] == "materializing"
    assert runtime_bootstrap["stage"] == "projected_seed_reuse"


def test_bootstrap_prefers_current_pointer_when_projecting_missing_effective_ui(monkeypatch) -> None:
    def _apply_state(ydoc: Y.YDoc) -> None:
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("ui").set(txn, "current_scenario", "prompt_engineer_scenario")

    captured: list[tuple[str, str, str, bool]] = []

    class _Manager:
        async def sync_to_yjs_async(
            self,
            scenario_id: str,
            webspace_id: str | None = None,
            *,
            space: str = "workspace",
            emit_event: bool = True,
        ) -> None:
            captured.append((scenario_id, str(webspace_id or ""), space, emit_event))

    store = _FakeStore(apply_state=_apply_state)
    monkeypatch.setattr(bootstrap_module, "_local_node_id", lambda: "node-1")
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _Manager())

    asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id=default_webspace_id(),
            default_scenario_id="web_desktop",
            space="dev",
        )
    )

    assert store.start_calls == 1
    assert store.apply_updates_calls == 1
    assert store.write_calls == 1
    assert captured == [("prompt_engineer_scenario", default_webspace_id(), "dev", False)]


def test_bootstrap_can_prefer_manifest_home_over_stale_current_pointer(monkeypatch) -> None:
    def _apply_state(ydoc: Y.YDoc) -> None:
        with ydoc.begin_transaction() as txn:
            ui_map = ydoc.get_map("ui")
            data_map = ydoc.get_map("data")
            ui_map.set(txn, "current_scenario", "web_desktop")
            ui_map.set(
                txn,
                "application",
                {
                    "desktop": {"pageSchema": {"id": "desktop"}},
                    "modals": {
                        "apps_catalog": {"pageSchema": {"id": "apps_catalog"}},
                        "widgets_catalog": {"pageSchema": {"id": "widgets_catalog"}},
                    },
                },
            )
            data_map.set(txn, "catalog", {"apps": [], "widgets": []})

    captured: list[tuple[str, str, str, bool]] = []

    class _Manager:
        async def sync_to_yjs_async(
            self,
            scenario_id: str,
            webspace_id: str | None = None,
            *,
            space: str = "workspace",
            emit_event: bool = True,
        ) -> None:
            captured.append((scenario_id, str(webspace_id or ""), space, emit_event))

    store = _FakeStore(apply_state=_apply_state)
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _Manager())

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id="desktop-dev",
            default_scenario_id="todo_list_5b9319fa",
            space="dev",
            prefer_default_scenario=True,
        )
    )

    assert result["scenario_id"] == "todo_list_5b9319fa"
    assert result["previous_scenario_id"] == "web_desktop"
    assert result["current_scenario_overridden"] is True
    assert captured == [("todo_list_5b9319fa", "desktop-dev", "dev", False)]


def test_bootstrap_projects_into_provided_ydoc_in_single_pass(monkeypatch) -> None:
    projected: list[tuple[str, str]] = []
    monkeypatch.setattr(bootstrap_module, "_local_node_id", lambda: "node-1")

    class _ProjectingManager:
        def project_scenario_to_doc(self, ydoc: Y.YDoc, scenario_id: str, *, space: str = "workspace") -> None:
            projected.append((scenario_id, space))
            with ydoc.begin_transaction() as txn:
                ui_map = ydoc.get_map("ui")
                data_map = ydoc.get_map("data")
                registry_map = ydoc.get_map("registry")
                ui_map.set(txn, "current_scenario", scenario_id)
                ui_map.set(
                    txn,
                    "scenarios",
                    {"node-1": {scenario_id: {"application": {"desktop": {"pageSchema": {"id": "prompt"}}}}}},
                )
                data_map.set(
                    txn,
                    "scenarios",
                    {"node-1": {scenario_id: {"catalog": {"apps": [{"id": "prompt"}], "widgets": []}}}},
                )
                registry_map.set(
                    txn,
                    "scenarios",
                    {"node-1": {scenario_id: {"widgets": [], "modals": ["prompt-modal"]}}},
                )

    store = _FakeStore()
    provided_doc = Y.YDoc()

    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _ProjectingManager())

    result = asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id=default_webspace_id(),
            default_scenario_id="prompt_engineer_scenario",
            space="dev",
            ydoc=provided_doc,
        )
    )

    assert projected == [("prompt_engineer_scenario", "dev")]
    assert store.start_calls == 1
    assert store.apply_updates_calls == 1
    assert store.write_calls == 1
    assert store.encode_calls == 0
    assert result["used_provided_ydoc"] is True
    assert result["mode"] == "scenario_projection"
    assert result["persisted_via"] == "diff"
    assert provided_doc.get_map("ui").get("current_scenario") == "prompt_engineer_scenario"
    runtime_bootstrap = dict(provided_doc.get_map("runtime").get("bootstrap") or {})
    assert runtime_bootstrap["scenario_id"] == "prompt_engineer_scenario"
    assert runtime_bootstrap["state"] == "materializing"
    assert runtime_bootstrap["stage"] == "scenario_projected"
    assert runtime_bootstrap["ready"] is False


def test_bootstrap_seed_fallback_uses_snapshot_when_incremental_write_fails(monkeypatch) -> None:
    class _FailingManager:
        async def sync_to_yjs_async(self, *args, **kwargs) -> None:  # noqa: ARG002
            raise FileNotFoundError("missing scenario payload")

    store = _FakeStore(incremental_write_ok=False)

    monkeypatch.setattr(bootstrap_module, "_local_node_id", lambda: "node-1")
    monkeypatch.setattr(bootstrap_module, "_scenario_manager", lambda: _FailingManager())

    asyncio.run(
        bootstrap_module.ensure_webspace_seeded_from_scenario(
            store,
            webspace_id=default_webspace_id(),
            default_scenario_id="web_desktop",
        )
    )

    assert store.write_calls == 2
    assert store.encode_calls == 2
    assert store.encoded_state is not None
    assert store.encoded_state["current_scenario"] == "web_desktop"


def test_bootstrap_seed_if_empty_uses_configured_default_webspace(monkeypatch) -> None:
    captured: list[tuple[object, str]] = []
    fake_store = object()

    async def _fake_ensure(store, *, webspace_id: str, **kwargs) -> None:  # noqa: ANN001
        captured.append((store, webspace_id))

    monkeypatch.setattr(bootstrap_module, "default_webspace_id", lambda: "desktop-main")
    monkeypatch.setattr(bootstrap_module, "get_ystore_for_webspace", lambda webspace_id: (fake_store, webspace_id)[0] if webspace_id == "desktop-main" else None)
    monkeypatch.setattr(bootstrap_module, "ensure_webspace_seeded_from_scenario", _fake_ensure)

    asyncio.run(bootstrap_module.bootstrap_seed_if_empty(fake_store))  # type: ignore[arg-type]

    assert captured == [(fake_store, "desktop-main")]
