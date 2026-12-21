from __future__ import annotations

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from adaos.services.bootstrap_runtime import BootstrapBootCoordinator, BootstrapLifecycleCoordinator
from adaos.services.bootstrap_runtime.boot_sequence import (
    _deferred_service_skills_delay_s,
    _deferred_service_skills_max_wait_s,
    _prepare_boot_environment,
    _service_skills_block_boot,
    _start_services_before_managed_nlu,
    _wait_for_first_paint_before_services,
)


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "scenario_url,scenario_branch,fail,expected",
    [
        ("https://registry.example/repo", "main", False, ["skill"]),
        ("https://registry.example/other", "main", False, ["skill", "scenario"]),
        ("https://registry.example/repo", "dev", False, ["skill", "scenario"]),
        ("https://registry.example/repo", "main", True, ["skill", "scenario"]),
    ],
)
def test_boot_prepares_one_workspace_source_after_a_success(
    tmp_path, monkeypatch, scenario_url, scenario_branch, fail, expected,
) -> None:
    from adaos.services import bootstrap

    calls = []

    def prepare_skill(_repo) -> None:
        calls.append("skill")
        if fail:
            raise RuntimeError("interrupted workspace source preparation")

    paths = SimpleNamespace(
        skills_dir=tmp_path / "workspace/skills",
        scenarios_dir=tmp_path / "workspace/scenarios",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        base_dir=tmp_path,
    )
    settings = SimpleNamespace(
        skills_monorepo_url="https://registry.example/repo",
        skills_monorepo_branch="main",
        scenarios_monorepo_url=scenario_url,
        scenarios_monorepo_branch=scenario_branch,
    )
    owner = SimpleNamespace(ctx=SimpleNamespace(paths=paths, settings=settings, sql=object(), git=object()))
    monkeypatch.delenv("ADAOS_TESTING", raising=False)
    monkeypatch.setattr(bootstrap, "ensure_schema", lambda _sql: None)
    monkeypatch.setattr(bootstrap.GitSkillRepository, "ensure", prepare_skill)
    monkeypatch.setattr(bootstrap.GitScenarioRepository, "ensure", lambda _repo: calls.append("scenario"))

    bootstrap.BootstrapService._prepare_environment(owner)
    assert calls == expected


async def test_boot_environment_keeps_ownership_until_native_preparation_finishes() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    finished = Event()

    def prepare() -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        finished.set()

    boot = asyncio.create_task(_prepare_boot_environment(SimpleNamespace(_prepare_environment=prepare)))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        for _attempt in range(2):
            boot.cancel("boot retired")
            await asyncio.sleep(0)
            assert not boot.done()
        assert not finished.is_set()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError, match="boot retired"):
            await asyncio.wait_for(boot, timeout=5)
    assert finished.is_set()


async def test_service_skills_do_not_block_boot_unless_explicitly_enabled(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_SERVICE_SKILLS_BLOCK_BOOT", raising=False)
    assert _service_skills_block_boot() is False

    monkeypatch.setenv("ADAOS_SERVICE_SKILLS_BLOCK_BOOT", "true")
    assert _service_skills_block_boot() is True

    monkeypatch.delenv("ADAOS_SERVICE_SKILLS_START_DELAY_S", raising=False)
    assert _deferred_service_skills_delay_s() == 30.0
    monkeypatch.setenv("ADAOS_SERVICE_SKILLS_START_DELAY_S", "0")
    assert _deferred_service_skills_delay_s() == 0.5

    monkeypatch.delenv("ADAOS_SERVICE_SKILLS_FIRST_PAINT_MAX_WAIT_S", raising=False)
    assert _deferred_service_skills_max_wait_s() == 120.0


async def test_service_start_waits_for_first_paint_after_minimum_delay(monkeypatch) -> None:
    sleeps: list[float] = []
    observations = iter([False, True])
    logs: list[str] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setenv("ADAOS_SERVICE_SKILLS_START_DELAY_S", "2")
    monkeypatch.setenv("ADAOS_SERVICE_SKILLS_FIRST_PAINT_MAX_WAIT_S", "30")
    monkeypatch.setattr(asyncio, "sleep", _sleep)
    monkeypatch.setattr(
        "adaos.services.yjs.gateway_ws.desktop_first_paint_observed",
        lambda: next(observations),
    )
    result = await _wait_for_first_paint_before_services(
        log=SimpleNamespace(
            info=lambda message, *_args: logs.append(message),
            debug=lambda *_args, **_kwargs: None,
        )
    )

    assert result == "first_paint_observed"
    assert sleeps == [2.0, 0.5]
    assert logs == [
        "desktop first paint observed before service skill startup waited_s=%.3f"
    ]


async def test_first_paint_barrier_requires_every_started_room_ready() -> None:
    from adaos.services.yjs import gateway_ws

    with gateway_ws._YROOM_LIFECYCLE_LOCK:
        previous = dict(gateway_ws._YROOM_LIFECYCLE)
        gateway_ws._YROOM_LIFECYCLE.clear()
        gateway_ws._YROOM_LIFECYCLE["desktop-dev"] = {
            "bootstrap_total": 1,
            "last_bootstrap_state": "ready",
            "open_total": 1,
        }
    try:
        assert gateway_ws.desktop_first_paint_observed() is True
        with gateway_ws._YROOM_LIFECYCLE_LOCK:
            gateway_ws._YROOM_LIFECYCLE["desktop"] = {
                "bootstrap_total": 1,
                "last_bootstrap_state": "starting",
                "open_total": 0,
            }
        assert gateway_ws.desktop_first_paint_observed() is False
        with gateway_ws._YROOM_LIFECYCLE_LOCK:
            gateway_ws._YROOM_LIFECYCLE["desktop"].update(
                last_bootstrap_state="ready",
                open_total=1,
            )
        assert gateway_ws.desktop_first_paint_observed() is True
    finally:
        with gateway_ws._YROOM_LIFECYCLE_LOCK:
            gateway_ws._YROOM_LIFECYCLE.clear()
            gateway_ws._YROOM_LIFECYCLE.update(previous)


async def test_installed_services_start_before_managed_nlu_maintenance() -> None:
    calls: list[str] = []
    state = SimpleNamespace()

    async def _start(stage: str) -> None:
        calls.append(stage)

    def _ensure(_log: object) -> dict[str, object]:
        calls.append("ensure_managed_nlu")
        return {"ok": True, "enabled": True, "installed": True}

    await _start_services_before_managed_nlu(
        state=state,
        start_service_skills=_start,
        ensure_managed_nlu_service_skills=_ensure,
        log=SimpleNamespace(
            warning=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
        ),
        service_activation_summary=lambda: {
            "eager_startup_skills": ("managed_nlu_skill",),
        },
    )

    assert calls == [
        "post_ready_start_service_skills",
        "ensure_managed_nlu",
        "post_managed_nlu_start_service_skills",
    ]
    assert state.managed_nlu_install_status["state"] == "ready"


async def test_managed_nlu_install_does_not_sweep_lazy_services() -> None:
    calls: list[str] = []
    state = SimpleNamespace()

    async def _start(stage: str) -> None:
        calls.append(stage)

    def _ensure(_log: object) -> dict[str, object]:
        calls.append("ensure_managed_nlu")
        return {"ok": True, "enabled": True, "installed": True}

    await _start_services_before_managed_nlu(
        state=state,
        start_service_skills=_start,
        ensure_managed_nlu_service_skills=_ensure,
        log=SimpleNamespace(
            warning=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
        ),
        start_initial_service_skills=False,
        service_activation_summary=lambda: {
            "known_service_total": 8,
            "eager_startup_skills": (),
        },
    )

    assert calls == ["ensure_managed_nlu"]
    assert state.managed_nlu_install_status["state"] == "ready"


async def test_unchanged_managed_nlu_does_not_repeat_service_startup() -> None:
    calls: list[str] = []
    state = SimpleNamespace()

    async def _start(stage: str) -> None:
        calls.append(stage)

    def _ensure(_log: object) -> dict[str, object]:
        calls.append("ensure_managed_nlu")
        return {"ok": True, "enabled": True, "installed": False}

    await _start_services_before_managed_nlu(
        state=state,
        start_service_skills=_start,
        ensure_managed_nlu_service_skills=_ensure,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    assert calls == ["post_ready_start_service_skills", "ensure_managed_nlu"]
    assert state.managed_nlu_install_status["installed"] is False


async def test_lazy_service_inventory_skips_initial_supervisor_sweep() -> None:
    calls: list[str] = []
    state = SimpleNamespace()

    async def _start(stage: str) -> None:
        calls.append(stage)

    def _ensure(_log: object) -> dict[str, object]:
        calls.append("ensure_managed_nlu")
        return {"ok": True, "enabled": False, "installed": False}

    await _start_services_before_managed_nlu(
        state=state,
        start_service_skills=_start,
        ensure_managed_nlu_service_skills=_ensure,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
        start_initial_service_skills=False,
    )

    assert calls == ["ensure_managed_nlu"]
    assert state.managed_nlu_install_status["state"] == "ready"


async def test_lifecycle_coordinator_serializes_boot_attempts() -> None:
    lifecycle = BootstrapLifecycleCoordinator()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[object] = []

    async def _boot(app: object) -> None:
        calls.append(app)
        entered.set()
        await release.wait()
        lifecycle.booted = True

    first = asyncio.create_task(lifecycle.run_once("app", _boot))
    await entered.wait()
    second = asyncio.create_task(lifecycle.run_once("ignored", _boot))
    await asyncio.sleep(0)

    assert calls == ["app"]
    release.set()
    await asyncio.gather(first, second)

    assert calls == ["app"]
    assert lifecycle.boot_in_progress is False
    assert lifecycle.boot_done.is_set()


async def test_lifecycle_coordinator_starts_named_task_once_and_resets() -> None:
    lifecycle = BootstrapLifecycleCoordinator()
    release = asyncio.Event()

    async def _worker() -> None:
        await release.wait()

    first = lifecycle.start_task_once("bootstrap-worker", _worker)
    second = lifecycle.start_task_once("bootstrap-worker", _worker)

    assert first is second
    assert lifecycle.find_live_task("bootstrap-worker") is first

    lifecycle.ready.set()
    lifecycle.booted = True
    await lifecycle.stop()

    assert first.cancelled()
    assert lifecycle.boot_tasks == []
    assert lifecycle.booted is False
    assert lifecycle.is_ready() is False


async def test_lifecycle_coordinator_replaces_and_tracks_tasks() -> None:
    lifecycle = BootstrapLifecycleCoordinator()
    release = asyncio.Event()
    old_stopped = asyncio.Event()
    replacement_started = asyncio.Event()

    async def _worker() -> None:
        try:
            await release.wait()
        finally:
            old_stopped.set()

    async def _replacement() -> None:
        assert old_stopped.is_set()
        replacement_started.set()
        await release.wait()

    old = lifecycle.start_task_once("bootstrap-worker", _worker)
    await asyncio.sleep(0)
    replacement, cancelled_previous = lifecycle.replace_task("bootstrap-worker", _replacement)
    await asyncio.gather(old, return_exceptions=True)
    await asyncio.wait_for(replacement_started.wait(), timeout=1.0)

    assert cancelled_previous is True
    assert old.cancelled()
    assert lifecycle.find_live_task("bootstrap-worker") is replacement

    external = asyncio.create_task(_worker(), name="external-worker")
    assert lifecycle.track_task(external) is external
    assert lifecycle.track_task(external) is external
    assert lifecycle.boot_tasks.count(external) == 1

    await lifecycle.stop()


async def test_lifecycle_coordinator_observes_process_wide_named_owner() -> None:
    first_lifecycle = BootstrapLifecycleCoordinator()
    second_lifecycle = BootstrapLifecycleCoordinator()
    release = asyncio.Event()
    starts = 0

    async def _worker() -> None:
        nonlocal starts
        starts += 1
        await release.wait()

    first = first_lifecycle.start_task_once("process-wide-bootstrap-worker", _worker)
    await asyncio.sleep(0)
    second = second_lifecycle.start_task_once("process-wide-bootstrap-worker", _worker)

    assert second is first
    assert starts == 1

    await first_lifecycle.stop()


async def test_boot_coordinator_uses_agent_context_bus(tmp_path) -> None:
    class _ContextBus:
        def subscribe(self, event_type, handler) -> None:
            pass

    class _StopAfterBusSelection(RuntimeError):
        pass

    class _IoBus:
        def __init__(self, *, core: object) -> None:
            assert core is context_bus

        async def connect(self) -> None:
            raise _StopAfterBusSelection

    class _Watchdog:
        report_control_lifecycle = object()
        emit_node_status = object()

    context_bus = _ContextBus()
    config = SimpleNamespace(role="member", node_id="node-1", subnet_id="subnet-1")
    service = SimpleNamespace(
        _booted=False,
        _lifecycle=SimpleNamespace(bind_app=lambda app: None),
        _log=SimpleNamespace(debug=lambda *args, **kwargs: None),
        _prepare_environment=lambda: None,
        _nats_policy=SimpleNamespace(runtime_candidate_mode=lambda: False),
        ctx=SimpleNamespace(bus=context_bus, config=config, paths=SimpleNamespace(state_dir=lambda: tmp_path)),
    )
    operations = SimpleNamespace(
        load_config=lambda **kwargs: config,
        status_watchdog_service=SimpleNamespace(
            from_environment=lambda **kwargs: _Watchdog(),
        ),
        report_hub_control_lifecycle_state=lambda config: None,
        should_emit_node_status=lambda **kwargs: False,
        bus=SimpleNamespace(emit=lambda *args, **kwargs: None),
        local_event_bus_type=_ContextBus,
        local_io_bus_type=_IoBus,
    )

    with pytest.raises(_StopAfterBusSelection):
        await BootstrapBootCoordinator().run(service, operations, SimpleNamespace())


def test_candidate_member_runtime_does_not_own_upstream_link() -> None:
    coordinator = BootstrapBootCoordinator()

    assert coordinator._member_runtime_owns_upstream(
        SimpleNamespace(runtime_transition_role=lambda: "active")
    ) is True
    assert coordinator._member_runtime_owns_upstream(
        SimpleNamespace(runtime_transition_role=lambda: "candidate")
    ) is False
