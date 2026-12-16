from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace

from adaos.apps.api import server
from adaos.services import builder as builder_service
from adaos.services.applications import runtime_selection as runtime_selection_service
from adaos.services.applications import store as application_store_module
from adaos.services.scenario import webspace_runtime
from adaos.services.skill import tool_contract as tool_contract_service


def test_post_ready_prewarm_delay_is_bounded(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_DELAY_SEC", "-1")
    assert server._post_ready_prewarm_delay_sec() == 0.0

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_DELAY_SEC", "999")
    assert server._post_ready_prewarm_delay_sec() == 30.0

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_DELAY_SEC", "invalid")
    assert server._post_ready_prewarm_delay_sec() == 1.5

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_FIRST_PAINT_MAX_WAIT_SEC", "-1")
    assert server._post_ready_prewarm_first_paint_max_wait_sec() == 0.0

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_FIRST_PAINT_MAX_WAIT_SEC", "999")
    assert server._post_ready_prewarm_first_paint_max_wait_sec() == 300.0

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_POST_PAINT_GRACE_SEC", "-1")
    assert server._post_ready_prewarm_post_paint_grace_sec() == 0.0

    monkeypatch.setenv("ADAOS_POST_READY_PREWARM_POST_PAINT_GRACE_SEC", "999")
    assert server._post_ready_prewarm_post_paint_grace_sec() == 300.0


def test_post_ready_prewarm_waits_for_started_room_first_paint(monkeypatch) -> None:
    from adaos.services.yjs import gateway_ws

    checks = iter((False, False, True))
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        gateway_ws,
        "desktop_first_paint_observed",
        lambda: next(checks),
    )
    monkeypatch.setattr(
        server,
        "_post_ready_prewarm_first_paint_max_wait_sec",
        lambda: 30.0,
    )
    monkeypatch.setattr(
        server,
        "_post_ready_prewarm_post_paint_grace_sec",
        lambda: 30.0,
    )
    monkeypatch.setattr(server.asyncio, "sleep", _sleep)

    result = asyncio.run(
        server._wait_for_first_paint_before_post_ready_prewarm(
            minimum_delay_sec=1.5,
        )
    )

    assert result == "first_paint_observed"
    assert sleeps == [1.5, 0.25, 0.25, 30.0]


def test_catalog_and_materialization_prewarm_stays_lazy_without_a_browser(monkeypatch) -> None:
    calls: list[object] = []
    app = SimpleNamespace(state=SimpleNamespace())

    class _Catalog:
        @classmethod
        def from_context(cls):
            calls.append("catalog_context")
            return cls()

        def list_projects(self, *, limit: int):
            calls.append(("catalog", limit))
            return []

    async def _prewarm_sources():
        calls.append("sources")
        return {"modes": {"workspace": {"declarations": 1}}}

    async def _hydrate(sources):
        calls.append(("hydrate", sources))
        return {
            "ok": True,
            "duration_ms": 2.0,
            "phases_ms": {"hydrate_webspaces": 1.0},
            "webspaces": [],
        }

    monkeypatch.setattr(server, "_post_ready_prewarm_delay_sec", lambda: 0.0)
    monkeypatch.setattr(
        server,
        "_post_ready_prewarm_first_paint_max_wait_sec",
        lambda: 0.0,
    )
    monkeypatch.setattr(builder_service, "BuilderProjectCatalogService", _Catalog)
    monkeypatch.setattr(
        webspace_runtime,
        "prewarm_webspace_materialization_sources",
        _prewarm_sources,
    )
    monkeypatch.setattr(
        webspace_runtime,
        "hydrate_webspace_materialization_statuses",
        _hydrate,
    )

    asyncio.run(server._run_post_ready_catalog_and_materialization_prewarm(app))

    assert calls == []
    status = app.state.post_ready_catalog_materialization_prewarm
    assert status["state"] == "deferred"
    assert status["skip_reason"] == "no_interactive_first_paint"
    assert status["phases_ms"] == {}


def test_catalog_and_materialization_prewarm_does_not_compete_with_interactive_browser(
    monkeypatch,
) -> None:
    from adaos.services.yjs import gateway_ws

    calls: list[str] = []
    app = SimpleNamespace(state=SimpleNamespace())

    async def _barrier(*, minimum_delay_sec: float) -> str:
        assert minimum_delay_sec >= 0.0
        return "first_paint_observed"

    monkeypatch.setattr(
        server,
        "_wait_for_first_paint_before_post_ready_prewarm",
        _barrier,
    )
    monkeypatch.setattr(gateway_ws, "active_yws_connection_total", lambda: 2)
    monkeypatch.setattr(
        builder_service.BuilderProjectCatalogService,
        "from_context",
        lambda: calls.append("catalog"),
    )

    asyncio.run(server._run_post_ready_catalog_and_materialization_prewarm(app))

    assert calls == []
    status = app.state.post_ready_catalog_materialization_prewarm
    assert status["state"] == "deferred"
    assert status["skip_reason"] == "interactive_first_paint_observed"
    assert status["active_yws_connections"] == 2
    assert status["phases_ms"] == {}


def test_interactive_home_prewarm_does_not_gate_http_or_compete_with_browser(
    monkeypatch,
) -> None:
    from adaos.services.yjs import gateway_ws

    app = SimpleNamespace(state=SimpleNamespace())
    called: list[str] = []

    async def _barrier(*, minimum_delay_sec: float) -> str:
        assert minimum_delay_sec == 1.0
        called.append("yielded")
        return "first_paint_observed"

    async def _warm():
        called.append("warm")
        return {"ok": True}

    monkeypatch.setattr(
        server,
        "_wait_for_first_paint_before_post_ready_prewarm",
        _barrier,
    )
    monkeypatch.setattr(gateway_ws, "active_yws_connection_total", lambda: 1)
    monkeypatch.setattr(server, "_prewarm_interactive_home_read_models", _warm)

    asyncio.run(server._run_post_ready_interactive_home_read_model_prewarm(app))

    assert called == ["yielded"]
    assert app.state.interactive_home_read_model_prewarm == {
        "ok": None,
        "state": "deferred",
        "reason": "interactive_session_active",
        "active_yws_connections": 1,
        "barrier": "first_paint_observed",
    }


def test_headless_prewarm_deadline_does_not_enqueue_work_before_navigation(monkeypatch) -> None:
    from adaos.services.yjs import gateway_ws

    app = SimpleNamespace(state=SimpleNamespace(application_registry_projection_epoch_id="boot"))
    probe = {"navigation": "preparing", "sockets": 0}

    async def expired(*, minimum_delay_sec: float) -> str:
        return "headless_grace_expired"

    navigation = SimpleNamespace(interactive_navigation_readiness=lambda **_: probe["navigation"])
    monkeypatch.setattr(server, "_wait_for_first_paint_before_post_ready_prewarm", expired)
    monkeypatch.setattr(server, "_application_registry_projection_service", lambda: SimpleNamespace(navigation=navigation))
    monkeypatch.setattr(gateway_ws, "active_yws_connection_total", lambda: probe["sockets"])

    def barrier() -> str:
        return asyncio.run(server._interactive_prewarm_barrier(app, minimum_delay_sec=0.0))

    assert barrier() == "application_registry_preparing"
    probe.update(navigation="ready", sockets=1)
    assert barrier() == "interactive_first_paint_pending"
    probe["sockets"] = 0
    assert barrier() == "headless_grace_expired"


def test_selected_trial_runtime_prewarm_is_bounded_to_selected_skill_components(
    monkeypatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    selection = SimpleNamespace(
        application_id="management",
        webspace_id="desktop",
        release_digest="sha256:release",
        runtime_root_ref="trial:candidate",
    )
    release = SimpleNamespace(
        project_release=SimpleNamespace(
            components=(
                SimpleNamespace(kind="scenario", artifact_id="web_desktop"),
                SimpleNamespace(kind="skill", artifact_id="web_desktop_runtime_skill"),
            )
        )
    )

    class _Store:
        def __init__(self, _root):
            pass

        def list_runtime_selections(self):
            return (selection,)

        def get_release(self, application_id, release_digest):
            assert application_id == "management"
            assert release_digest == "sha256:release"
            return release

    manager = SimpleNamespace(
        run_tool=lambda skill, tool, payload, **options: calls.append(
            (
                "run_tool",
                skill,
                tool,
                str(payload.get("section")),
                str(options.get("bypass_yjs_guard")),
            )
        )
        or {"ok": True}
    )
    runtime = SimpleNamespace(
        ready_manager=lambda skill: calls.append(("ready", skill)) or manager
    )
    monkeypatch.setattr(application_store_module, "ApplicationStore", _Store)
    monkeypatch.setattr(
        runtime_selection_service,
        "selected_trial_exact",
        lambda _ctx, webspace, application, digest, kind, component, classified: (
            calls.append(
                (
                    "select",
                    webspace,
                    application,
                    digest,
                    kind,
                    component,
                    str(classified),
                )
            )
            or runtime
        ),
    )
    monkeypatch.setattr(
        tool_contract_service,
        "declared_skill_webui_owner",
        lambda resolved, *, skill_name, dev: calls.append(
            ("manifest", skill_name, str(dev), str(resolved is manager))
        )
        or "shared",
    )
    monkeypatch.setattr(
        server,
        "_get_ctx",
        lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: ".tmp/state")),
    )

    result = asyncio.run(server._prewarm_selected_trial_runtimes())

    assert result["ok"] is True
    assert result["selection_total"] == 1
    assert result["warmed_total"] == 1
    assert [call[0] for call in calls] == [
        "select",
        "ready",
        "manifest",
        "run_tool",
        "run_tool",
    ]
    assert [call[3] for call in calls if call[0] == "run_tool"] == [
        "dashboard",
        "node_dashboard",
    ]


def test_selected_runtime_prewarm_does_not_compete_with_first_paint(monkeypatch) -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    calls: list[str] = []

    async def _barrier(*, minimum_delay_sec: float) -> str:
        assert minimum_delay_sec == 0.5
        calls.append("barrier")
        return "first_paint_observed"

    async def _warm_trials():
        calls.append("trials")
        return {"ok": True, "warmed": []}

    monkeypatch.setattr(
        server,
        "_wait_for_first_paint_before_post_ready_prewarm",
        _barrier,
    )
    monkeypatch.setattr(server, "_prewarm_selected_trial_runtimes", _warm_trials)

    asyncio.run(server._run_post_ready_selected_runtime_prewarm(app))

    assert calls == ["barrier"]
    assert app.state.selected_trial_runtime_prewarm["state"] == "deferred"
    assert app.state.selected_application_authority_prewarm["state"] == "deferred"


def test_selected_yjs_room_prewarm_keeps_retained_selections_off_the_http_startup_path(
    monkeypatch,
) -> None:
    from adaos.services.workspaces import index as workspace_index
    from adaos.services.yjs import gateway_ws

    calls: list[str] = []

    class _Server:
        async def get_room(self, webspace_id: str):
            calls.append(webspace_id)
            return SimpleNamespace(ready=True)

    monkeypatch.setattr(gateway_ws, "y_server", _Server())
    monkeypatch.setattr(workspace_index, "list_workspaces", lambda: [])
    source = {
        "warmed": [
            {"webspace_id": "desktop"},
            {"webspace_id": "desktop"},
            {"webspace_id": "desktop-dev"},
            {},
        ]
    }

    result = asyncio.run(server._prewarm_selected_yjs_rooms(source))

    assert calls == ["desktop"]
    assert result["ok"] is True
    assert result["warmed_total"] == 1


def test_selected_yjs_room_prewarm_does_not_scan_persisted_dev_rooms(
    monkeypatch,
    tmp_path,
) -> None:
    from adaos.services.workspaces import index as workspace_index
    from adaos.services.yjs import gateway_ws

    calls: list[str] = []

    class _Server:
        async def get_room(self, webspace_id: str):
            calls.append(webspace_id)
            return SimpleNamespace(ready=True)

    primary = tmp_path / "desktop-dev.ystore"
    other = tmp_path / "desktop-builder-dev.ystore"
    primary.write_bytes(b"primary")
    other.write_bytes(b"other")
    other.touch()
    monkeypatch.setattr(gateway_ws, "y_server", _Server())
    monkeypatch.setattr(
        workspace_index,
        "list_workspaces",
        lambda: (_ for _ in ()).throw(AssertionError('Dormant DEV discovery must remain lazy')),
    )

    result = asyncio.run(
        server._prewarm_selected_yjs_rooms({"warmed": [{"webspace_id": "desktop"}]})
    )

    assert calls == ["desktop"]
    assert result["warmed_total"] == 1


def test_selected_application_authority_prewarm_uses_exact_release(monkeypatch) -> None:
    from adaos.apps.api import tool_bridge

    calls: list[dict[str, object]] = []

    async def _prewarm(_ctx, **kwargs):
        calls.append(dict(kwargs))
        return {"ok": True, **kwargs}

    monkeypatch.setattr(
        tool_bridge,
        "prewarm_selected_application_tool_authority",
        _prewarm,
    )
    monkeypatch.setattr(server, "_get_ctx", lambda: object())
    source = {
        "warmed": [
            {
                "application_id": "web_desktop",
                "webspace_id": "desktop",
                "release_digest": "sha256:release",
                "skill": "web_desktop_runtime_skill",
            }
        ]
    }

    result = asyncio.run(server._prewarm_selected_application_authorities(source))

    assert result["ok"] is True
    assert result["warmed_total"] == 1
    assert calls[0]["release_digest"] == "sha256:release"
    assert calls[0]["scenario_id"] == "web_desktop"
    assert "get_system_overview" in calls[0]["public_tools"]


def test_yjs_gc_is_collected_on_owner_after_catalog_worker(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    owner_thread = threading.current_thread().name
    monkeypatch.setitem(sys.modules, "y_py", SimpleNamespace())
    monkeypatch.setattr(server.gc, "isenabled", lambda: True)
    monkeypatch.setattr(
        server.gc,
        "disable",
        lambda: calls.append(("disable", threading.current_thread().name)),
    )
    monkeypatch.setattr(
        server.gc,
        "collect",
        lambda: calls.append(("collect", threading.current_thread().name)) or 0,
    )
    monkeypatch.setattr(
        server.gc,
        "enable",
        lambda: calls.append(("enable", threading.current_thread().name)),
    )

    def _catalog_read() -> str:
        calls.append(("worker", threading.current_thread().name))
        return "ready"

    result = asyncio.run(server._to_thread_without_yjs_cyclic_gc(_catalog_read))

    assert result == "ready"
    assert [name for name, _thread in calls] == [
        "disable",
        "worker",
        "collect",
        "enable",
    ]
    assert calls[0][1] == owner_thread
    assert calls[1][1] != owner_thread
    assert calls[2][1] == owner_thread
    assert calls[3][1] == owner_thread


def test_api_runtime_routes_cyclic_gc_to_yjs_owner_thread(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    owner_thread = threading.current_thread().name
    monkeypatch.setitem(sys.modules, "y_py", SimpleNamespace())
    monkeypatch.setattr(server.gc, "isenabled", lambda: True)
    monkeypatch.setattr(server, "_yjs_owner_gc_interval_sec", lambda: 0.0)
    monkeypatch.setattr(
        server.gc,
        "disable",
        lambda: calls.append(("disable", threading.current_thread().name)),
    )
    monkeypatch.setattr(
        server.gc,
        "collect",
        lambda *_args: calls.append(("collect", threading.current_thread().name)) or 1,
    )
    monkeypatch.setattr(
        server.gc,
        "enable",
        lambda: calls.append(("enable", threading.current_thread().name)),
    )
    app = SimpleNamespace(state=SimpleNamespace())

    async def _exercise() -> None:
        async with server._yjs_owner_gc_runtime(app):
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    asyncio.run(_exercise())

    assert calls[0] == ("disable", owner_thread)
    assert calls[-1] == ("enable", owner_thread)
    assert any(name == "collect" for name, _thread in calls)
    assert all(thread == owner_thread for _name, thread in calls)
    assert app.state.yjs_owner_gc["active"] is False


def test_yjs_owner_gc_uses_allocation_threshold_and_age_bounded_old_generations() -> None:
    from adaos.services.yjs.owner_gc import OwnerGcSchedule

    schedule = OwnerGcSchedule.start(now=0, base_interval=30)
    def choose(now, count=700, busy=True):
        return schedule.choose(now=now, young_count=count, young_threshold=700, control_busy=busy)

    assert choose(0.1, 200) is None
    # Young cycles cannot accumulate for a full 30 seconds under load, but
    # frequent young scans never accelerate the older generation cadence.
    for index in range(1, 240):
        now = index * 0.5
        assert choose(now) == (0, "allocation_pressure")
        schedule.collected(0, now=now)
    assert choose(120) == (0, "allocation_pressure")
    assert choose(121, 0, False) is None
    assert choose(122, 0, False) == (1, "quiet_aged")
    schedule.collected(1, now=122)
    assert choose(242, 0) == (0, "idle_age")
    assert choose(272, 0) == (1, "age_bound")
    schedule.collected(1, now=272)
    assert choose(600, 0) == (0, "idle_age")
    assert choose(601, 0, False) == (0, "idle_age")
    assert choose(602, 0, False) == (2, "quiet_aged")
    schedule.collected(2, now=602)
    # Continuous traffic cannot indefinitely suppress old-cycle collection.
    assert choose(1261, 0, True) == (0, "idle_age")
    assert choose(1262, 0, True) == (2, "age_bound")

    promoted = OwnerGcSchedule.start(now=0, base_interval=30)
    assert promoted.choose(now=4, young_count=700, young_threshold=700, middle_count=40, control_busy=True) == (0, "allocation_pressure")
    assert promoted.choose(now=5, young_count=0, young_threshold=700, middle_count=40, control_busy=True) == (1, "promotion_bound")
    promoted.collected(1, now=5)
    assert promoted.choose(now=10, young_count=0, young_threshold=700, middle_count=10, control_busy=False) is None
    assert promoted.choose(now=11, young_count=0, young_threshold=700, middle_count=10, control_busy=False) == (1, "quiet_promoted")
