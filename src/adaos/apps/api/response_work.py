"""Bounded response materialization outside the realtime owner loop.

Tool results and compressed HTTP bodies are plain, already-authorized data.
They do not need the control/attachment executor or a live Yjs object.
"""
from __future__ import annotations

import json
from functools import partial
from inspect import iscoroutinefunction
from typing import Any, Callable

import anyio
from fastapi.encoders import jsonable_encoder
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware, GZipResponder, IdentityResponder
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send


_RESPONSE_WORK = anyio.CapacityLimiter(2)


async def run_response_work(function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(partial(function, *args, **kwargs), limiter=_RESPONSE_WORK)


def encode_json_bytes(value: Any) -> bytes:
    # Exact invocation results already contain only JSON data. Avoid a second
    # recursive FastAPI object graph for those often-large materializations.
    def encode(payload: Any) -> bytes:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")

    try:
        return encode(value)
    except (TypeError, ValueError, OverflowError):
        return encode(jsonable_encoder(value))


async def materialize_json_response(value: Any, *, status_code: int, raw_headers: list[tuple[bytes, bytes]]) -> Response:
    body = await run_response_work(encode_json_bytes, value)
    response = Response(body, status_code=status_code, media_type="application/json")
    # The injected FastAPI Response is a header/status accumulator. Its
    # placeholder length cannot describe these independently rendered bytes.
    response.raw_headers.extend((key, val) for key, val in raw_headers
                                if key.lower() not in {b"content-length", b"content-type"})
    return response


class _WorkerGZipResponder(GZipResponder):
    """Retain Starlette's streaming/header/exclusion policy, offload compression."""

    async def send_with_compression(self, message: Message) -> None:
        if message["type"] != "http.response.body" or self.content_encoding_set or self.content_type_is_excluded:
            await super().send_with_compression(message)
            return
        body = message.get("body", b"")
        more = bool(message.get("more_body", False))
        if not self.started and len(body) < self.minimum_size and not more:
            await super().send_with_compression(message)
            return

        compress = self.apply_compression
        if iscoroutinefunction(compress):
            compressed = await compress(body, more_body=more)
        else:
            compressed = await run_response_work(compress, body, more_body=more)
        if not self.started:
            self.started = True
            headers = MutableHeaders(raw=self.initial_message["headers"])
            headers.add_vary_header("Accept-Encoding")
            headers["Content-Encoding"] = self.content_encoding
            if more:
                del headers["Content-Length"]
            else:
                headers["Content-Length"] = str(len(compressed))
            await self.send(self.initial_message)
        message["body"] = compressed
        await self.send(message)


class WorkerGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if "gzip" in Headers(scope=scope).get("Accept-Encoding", ""):
            responder = _WorkerGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
        else:
            responder = IdentityResponder(self.app, self.minimum_size)
        await responder(scope, receive, send)
