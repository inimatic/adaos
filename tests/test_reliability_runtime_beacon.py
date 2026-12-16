from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace

from starlette.responses import JSONResponse

from adaos.services.reliability_runtime_beacon import ReliabilityRuntimeBeaconExecutor


def test_paired_runtime_beacon_observes_only_its_current_desktop(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import node_api
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services import personalization_runtime
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from adaos.services.workspaces import index

    room, other = "paired-runtime-beacon", "other-runtime-beacon"
    index.ensure_workspace(room)
    index.ensure_workspace(other)
    owner = DesktopPrincipal(SubjectRef("user", "beacon-owner"))
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "beacon-access.json"), owner=owner.actor)
    policy = DesktopAccessService(access)
    visitor = SubjectRef("user", "beacon-visitor")
    grant = policy.share(owner, room, visitor)
    access.put_session(SessionKey(session_id="beacon-session", key_id="fixture", subject=visitor,
                                  expires_at=time.time() + 3600))
    participant = DesktopPrincipal(SubjectRef("session", "beacon-session"), "beacon-session")
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda *_: access)
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: "beacon-test-subnet")
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-reliability-owner-token")
    headers = {"X-AdaOS-Desktop-Credential": policy.issue_credential(participant)["access_token"]}
    room_ready = revoke_during_read = False
    observed_rooms = []

    def observe(**kwargs):
        observed_rooms.append(kwargs["webspace_id"])
        if revoke_during_read:
            policy.revoke(owner, room, grant["grant_id"])
        return {"available": True, "selected_webspace_id": room, "assessment": {"state": "nominal"},
                "transport": {"server_ready": True, "active_yws_connections": 99, "room_open_total": 100},
                "selected_webspace": {"gateway_room": {"ready": room_ready},
                    "rebuild": {"materialization": {"ready": room_ready, "current_scenario": "fixture-protected-launcher"}}}}

    monkeypatch.setattr(node_api, "yjs_sync_runtime_snapshot", observe)
    monkeypatch.setattr(node_api, "_thin_runtime_reliability_response", lambda **_: JSONResponse({"memberAvailability": {"total": 9}}))
    app = FastAPI()
    app.include_router(node_api.router, prefix="/api/node")
    endpoint = "/api/node/reliability/runtime"
    with TestClient(app) as client:
        first = client.get(endpoint, params={"webspace_id": room}, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["stateSync"]["firstSyncState"] == "pending"
        assert "memberAvailability" not in first.json()
        assert "fixture-protected-launcher" not in first.text
        assert client.get(endpoint, params={"webspace_id": other}, headers=headers).status_code == 403
        assert client.get(endpoint, headers=headers).status_code == 403
        assert client.get("/api/node/reliability/details", params={"webspace_id": room}, headers=headers).status_code == 403
        assert observed_rooms == [room]

        room_ready = True
        current = client.get(endpoint, params={"webspace_id": room}, headers=headers)
        assert current.json()["stateSync"]["firstSyncState"] == "complete"
        assert current.headers["etag"] != first.headers["etag"]
        assert client.get(endpoint, params={"webspace_id": room},
                          headers={**headers, "If-None-Match": current.headers["etag"]}).status_code == 304
        assert client.get(endpoint, params={"webspace_id": room},
                          headers={"X-AdaOS-Token": "fixture-reliability-owner-token"}).json()["memberAvailability"]["total"] == 9
        revoke_during_read = True
        assert client.get(endpoint, params={"webspace_id": room}, headers=headers).status_code == 403
        assert client.get(endpoint, params={"webspace_id": room},
                          headers={**headers, "If-None-Match": current.headers["etag"]}).status_code == 403


def test_runtime_beacon_serves_explicit_stale_cache_after_callback_timeout(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_BEACON_TIMEOUT_S", "0.05")
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_BEACON_MAX_STALE_S", "5")
    runtime = ReliabilityRuntimeBeaconExecutor(max_workers=1)
    block = threading.Event()
    release = threading.Event()
    slow = False

    def _build(*, webspace_id: str) -> JSONResponse:
        nonlocal slow
        if slow:
            block.set()
            release.wait(timeout=2.0)
        return JSONResponse({"ok": True, "webspaceId": webspace_id, "builtAt": time.time()})

    async def _run() -> None:
        nonlocal slow
        fresh = await runtime.run(_build, webspace_id="desktop")
        assert fresh.status_code == 200
        assert fresh.headers["x-adaos-runtime-stale"] == "0"

        slow = True
        started = time.perf_counter()
        stale = await runtime.run(_build, webspace_id="desktop")
        assert time.perf_counter() - started < 0.25
        assert block.is_set()
        assert stale.status_code == 200
        assert stale.headers["x-adaos-runtime-stale"] == "1"
        assert stale.headers["x-adaos-runtime-fallback"] == "timeout"
        assert b'"webspaceId":"desktop"' in stale.body
        release.set()
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    snapshot = runtime.snapshot()
    assert snapshot["submitted_total"] == 2
    assert snapshot["timeout_total"] == 1
    assert snapshot["stale_served_total"] == 1
    assert snapshot["late_completed_total"] == 1


def test_runtime_beacon_coalesces_timed_out_requests_and_reports_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_BEACON_TIMEOUT_S", "0.05")
    runtime = ReliabilityRuntimeBeaconExecutor(max_workers=1)
    started = threading.Event()
    release = threading.Event()

    def _build() -> JSONResponse:
        started.set()
        release.wait(timeout=2.0)
        return JSONResponse({"ok": True})

    def _fallback(*, reason: str, timeout_s: float) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "reason": reason, "timeout": timeout_s},
            status_code=503,
        )

    async def _run() -> None:
        first = asyncio.create_task(runtime.run(_build, timeout_fallback=_fallback))
        while not started.is_set():
            await asyncio.sleep(0.001)
        second = asyncio.create_task(runtime.run(_build, timeout_fallback=_fallback))
        responses = await asyncio.gather(first, second)
        assert [response.status_code for response in responses] == [503, 503]
        release.set()
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    snapshot = runtime.snapshot()
    assert snapshot["submitted_total"] == 1
    assert snapshot["coalesced_total"] == 1
    assert snapshot["timeout_total"] == 2
    assert snapshot["unavailable_total"] == 2
    assert snapshot["late_completed_total"] == 1


def test_runtime_beacon_does_not_serve_cache_past_stale_window(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_BEACON_TIMEOUT_S", "0.05")
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_BEACON_MAX_STALE_S", "1")
    runtime = ReliabilityRuntimeBeaconExecutor(max_workers=1)
    release = threading.Event()
    slow = False

    def _build() -> JSONResponse:
        if slow:
            release.wait(timeout=2.0)
        return JSONResponse({"ok": True})

    def _fallback(*, reason: str, timeout_s: float) -> JSONResponse:
        return JSONResponse({"ok": False, "reason": reason, "timeout": timeout_s}, status_code=503)

    async def _run() -> None:
        nonlocal slow
        assert (await runtime.run(_build)).status_code == 200
        with runtime._lock:
            key = next(iter(runtime._cache))
            runtime._cache[key] = replace(runtime._cache[key], captured_at=time.time() - 5.0)
        slow = True
        response = await runtime.run(_build, timeout_fallback=_fallback)
        assert response.status_code == 503
        release.set()
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    snapshot = runtime.snapshot()
    assert snapshot["stale_served_total"] == 0
    assert snapshot["cache_expired_total"] == 1
    assert snapshot["unavailable_total"] == 1
