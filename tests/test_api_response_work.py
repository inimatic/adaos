from __future__ import annotations

import asyncio
import gzip
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from starlette.responses import Response, StreamingResponse

from adaos.apps.api import response_work


@pytest.mark.asyncio
async def test_http_json_materialization_does_not_block_owner(monkeypatch):
    owner = threading.get_ident()
    original = response_work.encode_json_bytes
    entered = threading.Event()
    release = threading.Event()

    def encode(value):
        assert threading.get_ident() != owner
        entered.set()
        assert release.wait(2)
        return original(value)

    monkeypatch.setattr(response_work, "encode_json_bytes", encode)
    task = asyncio.create_task(response_work.materialize_json_response(
        {"records": [{"value": "x" * 4096}] * 50}, status_code=201,
        raw_headers=[(b"x-adaos-invocation-id", b"fixture"), (b"content-length", b"0")],
    ))
    try:
        deadline = time.perf_counter() + 1
        while not entered.is_set() and time.perf_counter() < deadline:
            await asyncio.sleep(0.01)
        assert entered.is_set() and not task.done()
        await asyncio.sleep(0.02)
    finally:
        release.set()
    result = await task
    assert result.status_code == 201
    assert result.headers["x-adaos-invocation-id"] == "fixture"
    assert int(result.headers["content-length"]) == len(result.body)


@pytest.mark.asyncio
async def test_gzip_worker_preserves_nonstream_and_stream_contract(monkeypatch):
    owner = threading.get_ident()
    original = response_work._WorkerGZipResponder.apply_compression
    calls = []

    def compress(self, body, *, more_body):
        calls.append(threading.get_ident())
        assert threading.get_ident() != owner
        return original(self, body, more_body=more_body)

    monkeypatch.setattr(response_work._WorkerGZipResponder, "apply_compression", compress)
    app = FastAPI()
    app.add_middleware(response_work.WorkerGZipMiddleware, minimum_size=1024, compresslevel=5)
    payload = b"record" * 2000

    @app.get("/plain")
    async def plain():
        return Response(payload, headers={"X-Fixture": "plain"})

    @app.get("/stream")
    async def stream():
        async def chunks():
            yield payload[:2000]
            await asyncio.sleep(0)
            yield payload[2000:]
        return StreamingResponse(chunks())

    @app.get("/small")
    async def small():
        return Response(b"small")

    @app.get("/events")
    async def events():
        return Response(payload, media_type="text/event-stream")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Accept-Encoding": "gzip"}) as http:
        for path in ("/plain", "/stream"):
            result = await http.get(path)
            assert result.content == payload
            assert result.headers["Content-Encoding"] == "gzip"
            assert "Accept-Encoding" in result.headers["Vary"]
        assert (await http.get("/plain")).headers["X-Fixture"] == "plain"
        assert "Content-Encoding" not in (await http.get("/small")).headers
        assert "Content-Encoding" not in (await http.get("/events")).headers
    assert len(calls) >= 4


@pytest.mark.asyncio
async def test_gzip_worker_accepts_async_starlette_compression(monkeypatch):
    owner = threading.get_ident()
    payload = b"member snapshot" * 2000

    async def compress(self, body, *, more_body):
        assert threading.get_ident() == owner
        assert not more_body
        return gzip.compress(body, mtime=0)

    monkeypatch.setattr(response_work._WorkerGZipResponder, "apply_compression", compress)
    app = FastAPI()
    app.add_middleware(response_work.WorkerGZipMiddleware, minimum_size=1024)

    @app.get("/snapshot")
    async def snapshot():
        return Response(payload)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Accept-Encoding": "gzip"}) as http:
        result = await http.get("/snapshot")
    assert result.content == payload
    assert result.headers["Content-Encoding"] == "gzip"
    assert int(result.headers["Content-Length"]) == len(gzip.compress(payload, mtime=0))


@pytest.mark.asyncio
async def test_tool_cache_holds_immutable_wire_result_and_replays_a_fresh_value():
    from adaos.apps.api import tool_bridge

    value = {"ok": True, "result": {"items": [{"name": "original"}]}}
    entry = {"event": threading.Event()}
    await response_work.run_response_work(tool_bridge._tool_call_idempotency_store_result, entry, value)
    assert isinstance(entry["result_bytes"], bytes) and "result" not in entry
    value["result"]["items"][0]["name"] = "modified"
    response = Response()
    replay = await response_work.run_response_work(tool_bridge._tool_call_idempotency_replay, entry, response)
    assert replay["result"]["items"][0]["name"] == "original"
    assert response.headers["X-AdaOS-Idempotency-Replay"] == "1"


@pytest.mark.asyncio
async def test_large_tool_http_results_use_bounded_worker_and_preserve_wire_contract(monkeypatch):
    from adaos.apps.api import tool_bridge

    owner = threading.get_ident()
    original = response_work.encode_json_bytes
    calls = []
    value = {"ok": True, "result": {"items": [
        {"id": i, "text": "data" * 100, "keys": {"enabled": True, "name": str(i)}}
        for i in range(12000)
    ]}}

    def encode(payload):
        calls.append(threading.get_ident())
        assert calls[-1] != owner
        return original(payload)

    async def fixture_call(body, request, response, ctx):
        response.status_code = 202
        response.headers["X-AdaOS-Invocation-Id"] = "fixture"
        return value

    monkeypatch.setattr(response_work, "encode_json_bytes", encode)
    monkeypatch.setattr(tool_bridge, "call_tool", fixture_call)
    app = FastAPI()
    app.dependency_overrides[tool_bridge.require_tool_caller] = lambda: None
    app.dependency_overrides[tool_bridge.get_ctx] = lambda: None
    app.include_router(tool_bridge.router)
    app.add_middleware(response_work.WorkerGZipMiddleware, minimum_size=1024, compresslevel=5)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Accept-Encoding": "gzip"}) as http:
        request = {"tool": "fixture:read", "arguments": {}}
        results = await asyncio.gather(*(http.post("/tools/call", json=request) for _ in range(2)))
    for result in results:
        assert result.status_code == 202
        assert result.headers["X-AdaOS-Invocation-Id"] == "fixture"
        assert result.headers["Content-Encoding"] == "gzip"
        assert len(result.content) > 5 * 1024 * 1024
        assert result.json() == value
    assert len(calls) == 2
