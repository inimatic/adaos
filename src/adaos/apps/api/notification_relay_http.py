"""Check short-lived relay proofs at the final ASGI response boundary."""
import logging
from time import perf_counter, time

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_LOG = logging.getLogger(__name__)


def record_relay_check(scope: Scope, proof: dict, started: float) -> None:
    scope.setdefault("state", {})["notification_relay_check"] = (proof, started, perf_counter())


class NotificationRelayEgress:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/api/notification-relay/authorize" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        received = perf_counter()
        start = None
        replaced = False

        async def send_checked(message: Message) -> None:
            nonlocal start, replaced
            check = scope.get("state", {}).get("notification_relay_check")
            if message["type"] == "http.response.start" and message["status"] == 200 and check:
                # The worker result can wait in ASGI middleware under load.
                # Keep the headers until the body is ready for the socket.
                start = message
                return
            if message["type"] == "http.response.body" and start is not None:
                proof, started, checked = check
                headers = MutableHeaders(scope=start)
                queue_ms = (started - received) * 1000
                authority_ms = (checked - started) * 1000
                dispatch_ms = (perf_counter() - checked) * 1000
                headers.append(
                    "Server-Timing",
                    f"queue;dur={queue_ms:.1f}, authority;dur={authority_ms:.1f}, dispatch;dur={dispatch_ms:.1f}",
                )
                now = time()
                if proof["allowed"] and proof["valid_until"] <= now:
                    from adaos.services.notifications.relay import defer_source_check

                    _LOG.warning(
                        "Notification relay proof expired before HTTP response dispatch "
                        "queue_ms=%.1f authority_ms=%.1f dispatch_ms=%.1f expired_by_ms=%.1f",
                        queue_ms, authority_ms, dispatch_ms, (now - proof["valid_until"]) * 1000,
                    )
                    body = JSONResponse(defer_source_check(proof["intent_id"], now)).body
                    if "content-encoding" in headers:
                        del headers["content-encoding"]
                    headers["content-length"] = str(len(body))
                    await send(start)
                    await send({"type": "http.response.body", "body": body})
                    start, replaced = None, True
                    return
                await send(start)
                start = None
            if not replaced:
                await send(message)

        await self.app(scope, receive, send_checked)
