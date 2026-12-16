from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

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

    assert len(calls) == 1
    observed, options = calls[0]
    assert observed is ctx
    stop_requested = options.pop("stop_requested")
    assert not stop_requested()
    assert options == {"trigger": "sys.ready", "registry_notice": None, "preserve_dirty_development": True}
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
    monkeypatch.setattr(source_policy, "source_policy", lambda: {"branch": "main", "confirmed": True})

    def sync(_ctx, *, trigger, registry_notice, preserve_dirty_development, stop_requested):
        assert not stop_requested()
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
    from adaos.services import workspace_sync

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
    monkeypatch.setattr(
        workspace_sync,
        "_sync_workspace_sparse_to_registry_unlocked",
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
        "materialization_reconcile": {"status": "not_required", "requests": []},
    }


@pytest.mark.parametrize("deferred_phase", ["registry", "update"])
def test_resource_deferral_keeps_latest_verified_notice_without_false_completion(monkeypatch, deferred_phase):
    bus = _Bus()
    ctx = SimpleNamespace(bus=bus)
    calls = []
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    runtime._TASK = None
    runtime._PENDING_TRIGGER = None
    first = {"branch": "main", "revision": "a" * 40}
    latest = {"branch": "main", "revision": "b" * 40}

    def sync(_ctx, *, trigger, registry_notice, **_kwargs):
        calls.append((trigger, registry_notice))
        if len(calls) < 3:
            if deferred_phase == "registry":
                return {"ok": False, "deferred": True}
            return {"ok": True, "application_auto_update": {"status": "deferred"}}
        return {"ok": True, "application_auto_update": {"status": "completed"}}

    async def wait():
        assert not bus.events
        runtime.request_application_registry_sync("generic")
        if len(calls) == 2:
            runtime.request_application_registry_sync("verified", registry_notice=latest)
            runtime.request_application_registry_sync("generic")

    monkeypatch.setattr(runtime, "sync_workspace_sparse_to_registry", sync)
    monkeypatch.setattr(runtime, "_wait_for_admission", wait)

    async def exercise():
        runtime.request_application_registry_sync("verified", registry_notice=first)
        await runtime._TASK

    asyncio.run(exercise())
    assert calls == [("verified", first), ("verified", first), ("verified", latest)]
    assert len(bus.events) == 1
    assert bus.events[0].payload["registry_notice"] == latest


def test_registry_synchronization_admission_precedes_development_git_scan(monkeypatch):
    from adaos.services.runtime_pressure import GATE
    from adaos.services import workspace_sync

    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setattr(workspace_sync, "_development_workspace_preflight",
                        lambda _ctx: pytest.fail("Git scan began while realtime was protected"))
    GATE.start()
    try:
        GATE.observe({}, ("control:attachment_control",))
        assert workspace_sync.sync_workspace_sparse_to_registry(
            SimpleNamespace(), preserve_dirty_development=True
        ) == {"ok": False, "deferred": True, "reason": "runtime_unavailable"}
    finally:
        GATE.stop()


@pytest.mark.parametrize("dribbles", [False, True], ids=["stalled", "trickling"])
def test_cancelled_background_registry_download_releases_native_work(tmp_path, monkeypatch, dribbles):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    from adaos.services.git import archive, availability
    from adaos.services.runtime_lifecycle import wait_for_runtime_work

    entered, finish = threading.Event(), threading.Event()

    class SlowArchive(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x")
            self.wfile.flush()
            entered.set()
            if not dribbles:
                finish.wait(timeout=10)
                return
            for _ in range(100):
                if finish.wait(timeout=0.1):
                    break
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    break

        def log_message(self, *_):
            pass

    bus = _Bus()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    existing = workspace / "registry.json"
    existing.write_bytes(b"retained registry")
    ctx = SimpleNamespace(
        settings=SimpleNamespace(base_dir=tmp_path),
        paths=SimpleNamespace(workspace_dir=lambda: workspace, state_dir=lambda: tmp_path / "state"),
        git=SimpleNamespace(changed_files=lambda _path: []),
        bus=bus,
    )
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.delenv("SRC_BRANCH", raising=False)
    monkeypatch.setattr(availability, "get_git_availability", lambda **_: SimpleNamespace(enabled=False))

    async def exercise():
        work = asyncio.create_task(runtime._sync_once("sys.ready", None))
        try:
            assert await asyncio.to_thread(entered.wait, 6)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert await asyncio.to_thread(wait_for_runtime_work, 5), "HTTP download kept the runtime worker alive"
            assert existing.read_bytes() == b"retained registry"
            assert bus.events == []
        finally:
            finish.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), SlowArchive) as server:
        monkeypatch.setattr(archive, "github_zip_url", lambda *_, **__: f"http://127.0.0.1:{server.server_port}/")
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            asyncio.run(exercise())
        finally:
            server.shutdown()
            listener.join()


def test_registry_updates_queue_only_affected_applications(tmp_path, monkeypatch):
    from test_application_registry_navigation import application, release, selection

    from adaos.services.applications.materialization import request_materialization, request_path
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.workspaces import index

    bus = _Bus()
    ctx = SimpleNamespace(bus=bus, paths=SimpleNamespace(state_dir=lambda: tmp_path),
                          application_registry_profile_required=True)
    store = ApplicationStore(tmp_path)
    for application_id in ("management", "notes", "mail"):
        definition = store.save_application(application(application_id, application_id), expected_revision=0)
        current_release = release(definition, application_id)
        store.put_release(current_release)
        store.save_runtime_selection(selection(current_release, trial=False), expected_revision=0)
    request_materialization(ctx, "mail")
    unrelated = request_path(tmp_path, "mail")
    before = unrelated.read_bytes()
    addresses = []
    original_read = ApplicationStore.read_application_runtime_channel

    def observe_channel(self, application_id, *, require_addressed=False):
        addresses.append((application_id, require_addressed))
        return original_read(self, application_id, require_addressed=require_addressed)

    def unexpected_catalog(*args, **kwargs):
        raise AssertionError("the addressed update read the entire channel catalog")

    monkeypatch.setattr(index, "deleted_workspace_ids", set)
    monkeypatch.setattr(ApplicationStore, "read_application_runtime_channel", observe_channel)
    monkeypatch.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", unexpected_catalog)
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "sync_workspace_sparse_to_registry", lambda *_args, **_kwargs: {
        "ok": True, "application_auto_update": {"status": "completed", "outcomes": [
            {"application_id": "management", "status": "succeeded", "result": {
                "shared_dependency_rebindings": [{"application_id": "notes"}]}},
            {"application_id": "mail", "status": "failed"},
        ]},
    })
    monkeypatch.setattr(runtime, "_publish_contribution_notification", lambda _: None)
    assert asyncio.run(runtime._sync_once("applications.registry.updated", None)) is True
    assert addresses == [("management", True), ("notes", True)]
    reconciled = bus.events[0].payload["result"]["materialization_reconcile"]
    assert reconciled["status"] == "queued"
    assert [item["application_id"] for item in reconciled["requests"]] == ["management", "notes"]
    assert all(request_path(tmp_path, application_id).is_file() for application_id in ("management", "notes"))
    assert unrelated.read_bytes() == before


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
