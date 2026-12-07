from __future__ import annotations

import asyncio
from types import SimpleNamespace

from adaos.services.applications import auto_update_runtime as runtime


class _Bus:
    def __init__(self) -> None:
        self.events = []

    def publish(self, event) -> None:
        self.events.append(event)


def test_runtime_ready_schedules_registry_sync_on_running_loop(monkeypatch) -> None:
    bus = _Bus()
    ctx = SimpleNamespace(bus=bus)
    calls = []
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "_startup_delay_s", lambda: 0.0)
    monkeypatch.setattr(runtime, "_materialization_refresh_webspaces", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        runtime,
        "sync_workspace_sparse_to_registry",
        lambda observed, **kwargs: calls.append((observed, kwargs))
        or {
            "ok": True,
            "application_auto_update": {
                "status": "completed",
                "applied_count": 1,
            },
        },
    )
    runtime._TASK = None
    runtime._PENDING_TRIGGER = None

    async def exercise() -> None:
        await runtime.on_runtime_ready(None)
        assert runtime._TASK is not None
        await runtime._TASK

    asyncio.run(exercise())

    assert calls == [(ctx, {"trigger": "sys.ready", "registry_notice": None})]
    assert len(bus.events) == 1
    assert bus.events[0].type == "applications.auto_update.completed"
    assert bus.events[0].payload["trigger"] == "sys.ready"
    assert bus.events[0].payload["result"]["applied_count"] == 1


def test_runtime_registry_event_coalesces_while_sync_is_running(monkeypatch) -> None:
    bus = _Bus()
    ctx = SimpleNamespace(bus=bus)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "_materialization_refresh_webspaces", lambda *_args, **_kwargs: [])
    runtime._TASK = None
    runtime._PENDING_TRIGGER = None

    def sync(observed, **kwargs):
        calls.append(observed)
        if len(calls) == 1:
            started_loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), started_loop).result()
        return {"ok": True, "application_auto_update": {"status": "completed"}}

    monkeypatch.setattr(runtime, "sync_workspace_sparse_to_registry", sync)

    async def exercise() -> None:
        nonlocal started_loop
        started_loop = asyncio.get_running_loop()
        await runtime.on_application_registry_updated(None)
        await started.wait()
        await runtime.on_application_registry_updated(None)
        release.set()
        assert runtime._TASK is not None
        await runtime._TASK

    started_loop = None
    asyncio.run(exercise())

    assert len(calls) == 2
    assert [event.payload["trigger"] for event in bus.events] == [
        "applications.registry.updated",
        "applications.registry.updated",
    ]


def test_verified_notice_survives_startup_and_a_failed_sync(monkeypatch):
    from adaos.services import source_policy
    bus = _Bus()
    ctx = SimpleNamespace(bus=bus)
    calls = []
    revision = "a" * 40
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "_startup_delay_s", lambda: 0)
    monkeypatch.setattr(runtime, "_development_workspace_preflight", lambda _: None)
    monkeypatch.setattr(source_policy, "source_policy", lambda: {"branch": "main", "confirmed": True})

    def sync(_ctx, *, trigger, registry_notice):
        calls.append((trigger, registry_notice))
        if trigger == "sys.ready":
            raise OSError("temporarily disconnected")
        return {"ok": True}

    monkeypatch.setattr(runtime, "sync_workspace_sparse_to_registry", sync)
    async def exercise():
        await runtime.on_runtime_ready(None)
        await runtime.on_application_registry_updated(SimpleNamespace(payload={"source_branch": "main", "registry_revision": revision}))
        await runtime.on_application_registry_updated(SimpleNamespace(payload={"source_branch": "dev2027", "registry_revision": "b" * 40}))
        runtime.request_application_registry_sync("registry_event")
        await runtime._TASK

    asyncio.run(exercise())
    assert [row[0] for row in calls] == ["sys.ready", "applications.registry.updated"]
    assert calls[1][1] == bus.events[-1].payload["registry_notice"]
    assert calls[1][1]["revision"] == revision and calls[1][1]["received_at"]


def test_runtime_skips_dirty_development_workspace_without_registry_mutation(
    monkeypatch,
) -> None:
    bus = _Bus()
    ctx = SimpleNamespace(
        bus=bus,
        paths=SimpleNamespace(workspace_dir=lambda: "C:/workspace"),
        git=SimpleNamespace(changed_files=lambda _root: ["skills/mail/skill.yaml"]),
    )
    calls = []
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "_startup_delay_s", lambda: 0.0)
    monkeypatch.setattr(runtime, "_materialization_refresh_webspaces", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        runtime,
        "sync_workspace_sparse_to_registry",
        lambda observed: calls.append(observed),
    )
    runtime._TASK = None
    runtime._PENDING_TRIGGER = None

    async def exercise() -> None:
        await runtime.on_runtime_ready(None)
        assert runtime._TASK is not None
        await runtime._TASK

    asyncio.run(exercise())

    assert calls == []
    assert len(bus.events) == 1
    assert bus.events[0].payload["workspace_sync_ok"] is True
    assert bus.events[0].payload["result"] == {
        "schema": "adaos.application.auto_update_run.v1",
        "status": "skipped",
        "reason": "dirty_development_workspace",
        "changed_count": 1,
        "materialization_reconcile": {
            "status": "not_required",
            "trigger": "sys.ready",
            "webspace_count": 0,
            "refreshed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "webspaces": [],
        },
    }


def test_startup_recovers_all_selected_stable_webspaces(monkeypatch) -> None:
    from adaos.services.workspaces import index

    selections = (
        SimpleNamespace(
            webspace_id="aaa-deleted",
            application_id="management",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
        SimpleNamespace(
            webspace_id="aaa-live",
            application_id="management",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
        SimpleNamespace(
            webspace_id="desktop",
            application_id="management",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
        SimpleNamespace(
            webspace_id="office",
            application_id="notes",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
        SimpleNamespace(
            webspace_id="preview",
            application_id="builder",
            source="local_trial",
            runtime_root_ref="trial:candidate-one",
        ),
    )
    monkeypatch.setattr(runtime, "_runtime_selections_for_context", lambda _ctx: selections)
    monkeypatch.setattr(index, "deleted_workspace_ids", lambda: {"aaa-deleted"})

    assert runtime._materialization_refresh_webspaces(
        SimpleNamespace(),
        {"status": "completed", "applied_count": 0},
        recover_all_stable=True,
    ) == ["desktop", "aaa-live", "office"]


def test_registry_update_refreshes_only_affected_application_webspaces(monkeypatch) -> None:
    from adaos.services.workspaces import index

    selections = (
        SimpleNamespace(
            webspace_id="desktop",
            application_id="management",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
        SimpleNamespace(
            webspace_id="office",
            application_id="notes",
            source="stable_installation",
            runtime_root_ref="workspace",
        ),
    )
    monkeypatch.setattr(runtime, "_runtime_selections_for_context", lambda _ctx: selections)
    monkeypatch.setattr(index, "deleted_workspace_ids", lambda: set())

    assert runtime._materialization_refresh_webspaces(
        SimpleNamespace(),
        {
            "outcomes": [
                {"application_id": "management", "status": "succeeded"},
                {"application_id": "notes", "status": "failed"},
            ]
        },
        recover_all_stable=False,
    ) == ["desktop"]


def test_materialization_reconcile_continues_after_webspace_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        runtime,
        "_materialization_refresh_webspaces",
        lambda *_args, **_kwargs: ["desktop", "office"],
    )

    async def refresh(webspace_id: str):
        if webspace_id == "desktop":
            raise RuntimeError("busy")
        return {"ok": True, "accepted": True, "scenario_id": "notes"}

    monkeypatch.setattr(runtime, "_refresh_webspace_materialization", refresh)

    result = asyncio.run(
        runtime._reconcile_application_materializations(
            SimpleNamespace(),
            {"status": "completed"},
            trigger="applications.registry.updated",
        )
    )

    assert result["status"] == "failed"
    assert result["refreshed_count"] == 1
    assert result["failed_count"] == 1
    assert [item["webspace_id"] for item in result["webspaces"]] == [
        "desktop",
        "office",
    ]


def test_materialization_reconcile_treats_concurrent_deletion_as_terminal(monkeypatch) -> None:
    from adaos.services.workspaces.index import WorkspaceDeletedError

    monkeypatch.setattr(
        runtime, "_materialization_refresh_webspaces", lambda *_args, **_kwargs: ["desktop", "retired"]
    )

    async def refresh(webspace_id: str):
        if webspace_id == "retired":
            raise WorkspaceDeletedError("workspace_deleted:retired")
        return {"ok": True, "accepted": True, "scenario_id": "home"}

    monkeypatch.setattr(runtime, "_refresh_webspace_materialization", refresh)
    result = asyncio.run(runtime._reconcile_application_materializations(
        SimpleNamespace(), {}, trigger="sys.ready"
    ))
    assert result["status"] == "completed"
    assert result["refreshed_count"] == 1
    assert result["failed_count"] == 0
    assert result["skipped_count"] == 1
    assert result["webspaces"][-1]["reason"] == "workspace_deleted"


def test_materialization_refresh_preserves_current_navigation_fence(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence

    observed = {}

    async def rebuild(webspace_id: str, **kwargs):
        observed.update(webspace_id=webspace_id, **kwargs)
        return {"ok": True, "accepted": True}

    monkeypatch.setattr(
        projection_convergence,
        "current_navigation_projection",
        lambda webspace_id: {
            "ready": True,
            "reason": "projected_navigation",
            "request_id": f"nav:{webspace_id}:current",
            "scenario_id": "site-studio",
        },
    )
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)

    result = asyncio.run(runtime._refresh_webspace_materialization("desktop"))

    assert result["ok"] is True
    assert observed["request_id"] == "nav:desktop:current"
    assert observed["scenario_id"] == "site-studio"
    assert observed["scenario_resolution"] == "active_projection"
    assert observed["action"] == "runtime_selection_refresh"


def test_materialization_refresh_defers_while_navigation_is_unpublished(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence

    rebuilds = []
    monkeypatch.setattr(
        projection_convergence,
        "current_navigation_projection",
        lambda _webspace_id: {
            "ready": False,
            "reason": "navigation_in_progress",
            "request_id": "nav:new",
            "scenario_id": None,
        },
    )
    monkeypatch.setattr(
        webspace_runtime,
        "rebuild_webspace_from_sources",
        lambda *args, **kwargs: rebuilds.append((args, kwargs)),
    )

    result = asyncio.run(runtime._refresh_webspace_materialization("desktop"))

    assert result == {
        "ok": False,
        "accepted": False,
        "webspace_id": "desktop",
        "error": "navigation_in_progress",
    }
    assert rebuilds == []


def test_dirty_workspace_preflight_does_not_change_production(monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "prod")
    ctx = SimpleNamespace(
        paths=SimpleNamespace(workspace_dir=lambda: "C:/workspace"),
        git=SimpleNamespace(changed_files=lambda _root: ["skills/mail/skill.yaml"]),
    )

    assert runtime._development_workspace_preflight(ctx) is None


def test_addressed_update_thanks_the_local_reporter(monkeypatch) -> None:
    bus = _Bus()
    ctx = SimpleNamespace(bus=bus)
    notifications = []
    reports = SimpleNamespace(
        receive=lambda **_kwargs: [],
        get_report=lambda report_id: {"report_id": report_id}
        if report_id == "report.local"
        else None,
    )
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(
        "adaos.services.applications.get_development_report_service",
        lambda: reports,
    )
    monkeypatch.setattr(
        "adaos.services.platform_notifications.append_platform_notification",
        lambda **kwargs: notifications.append(kwargs) or {"ok": True},
    )

    runtime._publish_contribution_notification(
        {
            "run_id": "run.one",
            "webspace_id": "desktop",
            "updated_at": "2026-09-26T00:00:00+00:00",
            "outcomes": [
                {
                    "application_id": "marketplace",
                    "status": "succeeded",
                    "addresses_report_ids": ["report.local", "report.other"],
                }
            ],
        }
    )

    assert len(notifications) == 1
    notice = notifications[0]["item"]
    assert notice["details"]["addressed_report_ids"] == ["report.local"]
    assert notice["details"]["contribution_count"] == 1
    assert "Благодарим за вклад" in notice["message"]
