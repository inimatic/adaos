from __future__ import annotations

import asyncio
import contextvars
import threading
import time
import pytest

from adaos.services import runtime_executor


def test_browser_control_busy_hint_uses_recent_lane_pressure_and_bounds(monkeypatch):
    lane = "revocation_control"
    now = time.perf_counter()
    monkeypatch.setitem(runtime_executor._STATE, f"{lane}_configured_workers", 2)
    monkeypatch.setitem(runtime_executor._STATE, f"{lane}_pending", 4)
    monkeypatch.setitem(runtime_executor._CONTROL_NATIVE_TIMINGS, lane, [(now, 150.0, 1300.0)])
    monkeypatch.setitem(runtime_executor._CONTROL_DELIVERY_DELAYS, lane, [(now, 6086.0)])

    assert runtime_executor.browser_control_busy_close_reason(lane) == "browser_control_busy;retry_after_ms=8686"
    monkeypatch.setitem(runtime_executor._CONTROL_DELIVERY_DELAYS, lane, [(now, 45_000.0)])
    assert runtime_executor.browser_control_busy_close_reason(lane) == "browser_control_busy;retry_after_ms=30000"
    monkeypatch.setitem(runtime_executor._CONTROL_DELIVERY_DELAYS, lane, [(now - 60, 45_000.0)])
    assert runtime_executor.browser_control_busy_close_reason(lane) == runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON


def test_runtime_default_executor_is_fully_started_before_use(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_DEFAULT_EXECUTOR_WORKERS", "4")
    monkeypatch.setenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS", "2")
    monkeypatch.setenv("ADAOS_RUNTIME_BROWSER_CONTROL_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def _run() -> None:
        snapshot = await runtime_executor.install_runtime_default_executor()

        assert snapshot["state"] == "ready"
        assert snapshot["configured_workers"] == 4
        assert snapshot["live_threads"] == 4
        assert snapshot["interactive_configured_workers"] == 2
        assert snapshot["interactive_live_threads"] == 2
        assert snapshot["browser_control_configured_workers"] == 2
        assert snapshot["browser_control_live_threads"] == 2

        def _unexpected_thread_start(_self) -> None:
            raise AssertionError("to_thread must use a prestarted runtime worker")

        with monkeypatch.context() as thread_patch:
            thread_patch.setattr(threading.Thread, "start", _unexpected_thread_start)
            results = await asyncio.gather(
                *(asyncio.to_thread(lambda value=value: value) for value in range(8))
            )
            marker = contextvars.ContextVar("interactive_marker", default="missing")
            marker.set("preserved")
            interactive = await runtime_executor.run_runtime_interactive(marker.get)
            browser = await runtime_executor.run_runtime_browser_control(marker.get)

        assert results == list(range(8))
        assert interactive == "preserved"
        assert browser == "preserved"

    asyncio.run(_run())


def test_runtime_interactive_executor_reports_queue_pressure(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def _run() -> None:
        await runtime_executor.install_runtime_interactive_executor()
        entered = threading.Barrier(3)
        release = threading.Event()

        def _blocked(value: int) -> int:
            entered.wait(timeout=5.0)
            release.wait(timeout=5.0)
            return value

        first = asyncio.create_task(runtime_executor.run_runtime_interactive(_blocked, 1))
        second = asyncio.create_task(runtime_executor.run_runtime_interactive(_blocked, 2))
        await asyncio.to_thread(entered.wait, 5.0)
        third = asyncio.create_task(runtime_executor.run_runtime_interactive(lambda: 3))
        await asyncio.sleep(0.05)
        release.set()

        assert await asyncio.gather(first, second, third) == [1, 2, 3]
        snapshot = runtime_executor.runtime_default_executor_snapshot()
        assert snapshot["interactive_submitted_total"] == 3
        assert snapshot["interactive_completed_total"] == 3
        assert snapshot["interactive_failed_total"] == 0
        assert snapshot["interactive_inflight"] == 0
        assert snapshot["interactive_max_queue_wait_ms"] >= 40.0
        assert snapshot["interactive_max_execution_ms"] >= 40.0

    try:
        asyncio.run(_run())
    finally:
        runtime_executor._reset_runtime_default_executor_for_tests()


def test_switch_observations_leave_capacity_for_navigation_after_waiter_cancellation(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def run() -> None:
        await runtime_executor.install_runtime_interactive_executor()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        next_entered = threading.Event()

        def held_observation() -> None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

        first = asyncio.create_task(runtime_executor.run_runtime_interactive_observation(held_observation))
        next_read = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            next_read = asyncio.create_task(runtime_executor.run_runtime_interactive_observation(next_entered.set))
            marker = contextvars.ContextVar("navigation_marker", default="missing")
            marker.set("navigation")
            current = await asyncio.wait_for(runtime_executor.run_runtime_interactive(marker.get), 2)
            assert current == "navigation"
            assert not next_entered.is_set()
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            if next_read is not None:
                await asyncio.wait_for(next_read, 2)
        assert next_entered.is_set()

    try:
        asyncio.run(run())
    finally:
        runtime_executor._reset_runtime_default_executor_for_tests()


def test_browser_control_is_independent_of_background_and_interactive_queues(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_DEFAULT_EXECUTOR_WORKERS", "2")
    monkeypatch.setenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS", "2")
    monkeypatch.setenv("ADAOS_RUNTIME_BROWSER_CONTROL_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def _run() -> None:
        await runtime_executor.install_runtime_default_executor()
        entered = [threading.Event() for _ in range(4)]
        release = threading.Event()

        def blocked(index):
            entered[index].set()
            assert release.wait(5)

        tasks = [asyncio.create_task(asyncio.to_thread(blocked, i)) for i in range(2)]
        tasks += [asyncio.create_task(runtime_executor.run_runtime_interactive(blocked, i)) for i in range(2, 4)]
        try:
            async def wait_entered():
                while not all(item.is_set() for item in entered):
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(wait_entered(), 2)
            marker = contextvars.ContextVar("browser_marker", default="missing")
            marker.set("verified-context")
            assert await asyncio.wait_for(runtime_executor.run_runtime_browser_control(marker.get), 1) == "verified-context"
            assert not any(task.done() for task in tasks)
        finally:
            release.set()
            await asyncio.gather(*tasks)

    try:
        asyncio.run(_run())
    finally:
        runtime_executor._reset_runtime_default_executor_for_tests()


def test_browser_control_pending_capacity_tracks_native_completion_and_cancellation(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_BROWSER_CONTROL_WORKERS", "2")
    monkeypatch.setenv("ADAOS_RUNTIME_BROWSER_CONTROL_PENDING_LIMIT", "3")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def _run() -> None:
        await runtime_executor.install_runtime_browser_control_executor()
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()

        def blocked(index):
            entered[index].set()
            assert release.wait(5)

        workers = [asyncio.create_task(runtime_executor.run_runtime_browser_control(blocked, i)) for i in range(2)]

        async def until(predicate):
            while not predicate():
                await asyncio.sleep(0.001)

        queued = None
        try:
            await asyncio.wait_for(until(lambda: all(item.is_set() for item in entered)), 2)
            queued = asyncio.create_task(runtime_executor.run_runtime_browser_control(lambda: 1))
            await asyncio.wait_for(until(lambda: runtime_executor.runtime_default_executor_snapshot()["browser_control_pending"] == 3), 1)
            with pytest.raises(runtime_executor.BrowserControlBusy):
                await runtime_executor.run_runtime_browser_control(lambda: 2)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            await asyncio.wait_for(until(lambda: runtime_executor.runtime_default_executor_snapshot()["browser_control_pending"] == 2), 1)
            # A running call cancelled by an HTTP waiter still owns its slot.
            workers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await workers[0]
            assert runtime_executor.runtime_default_executor_snapshot()["browser_control_pending"] == 2
        finally:
            release.set()
            await asyncio.gather(*workers, return_exceptions=True)
        await asyncio.wait_for(until(lambda: runtime_executor.runtime_default_executor_snapshot()["browser_control_pending"] == 0), 2)
        snapshot = runtime_executor.runtime_default_executor_snapshot()
        assert snapshot["browser_control_rejected_total"] == 1
        assert snapshot["browser_control_cancelled_total"] == 1
        assert snapshot["browser_control_completed_total"] == 2

    try:
        asyncio.run(_run())
    finally:
        runtime_executor._reset_runtime_default_executor_for_tests()


@pytest.mark.asyncio
async def test_control_delivery_delay_is_observed_separately_from_native_work():
    runtime_executor._reset_runtime_default_executor_for_tests()
    await runtime_executor.install_runtime_default_executor()
    submitted = threading.Event()
    release = threading.Event()

    def observe():
        submitted.set()
        assert release.wait(5)
        return "observed"

    try:
        task = asyncio.create_task(runtime_executor.run_runtime_revocation_control(observe))
        assert await asyncio.to_thread(submitted.wait, 2)
        release.set()
        # A completed native invocation has to wait for this event loop turn.
        time.sleep(0.1)
        assert await task == "observed"
        result = runtime_executor.runtime_default_executor_snapshot()
        assert result["revocation_control_last_delivery_delay_ms"] >= 40
    finally:
        release.set()
        runtime_executor._reset_runtime_default_executor_for_tests()


@pytest.mark.asyncio
async def test_busy_admitted_and_attachment_lanes_cannot_starve_revocation_or_system(monkeypatch):
    monkeypatch.setenv("ADAOS_RUNTIME_BROWSER_CONTROL_WORKERS", "2")
    monkeypatch.setenv("ADAOS_RUNTIME_ATTACHMENT_CONTROL_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()
    release = threading.Event()
    entered = [threading.Event() for _ in range(4)]

    def blocked(index):
        entered[index].set()
        assert release.wait(5)

    tasks = []
    try:
        await runtime_executor.install_runtime_browser_control_executor()
        tasks = [asyncio.create_task(runtime_executor.run_runtime_browser_control(blocked, i)) for i in range(2)]
        tasks += [asyncio.create_task(runtime_executor.run_runtime_attachment_control(blocked, i)) for i in range(2, 4)]
        for signal in entered:
            assert await asyncio.to_thread(signal.wait, 2)
        result = await asyncio.wait_for(runtime_executor.run_runtime_revocation_control(lambda: "current"), 0.5)
        assert result == "current"
        assert await asyncio.wait_for(runtime_executor.run_runtime_system_control(lambda: "health"), 0.5) == "health"
        assert all(not task.done() for task in tasks)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        runtime_executor._reset_runtime_default_executor_for_tests()
