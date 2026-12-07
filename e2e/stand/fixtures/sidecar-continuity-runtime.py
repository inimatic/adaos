"""Disposable Core command endpoint for the realtime transport qualification.

This process owns no Yjs room. It records synthetic command effects so that
an ACK lost during process termination cannot masquerade as a safe replay.
"""

import argparse
import json
from pathlib import Path

from aiohttp import WSMsgType, web


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args()

    async def events(request):
        if (
            request.query.get("token") != "fixture-node-owner"
            and request.query.get("desktop_token") != "adaos-desktop-v1.fixture-owner"
        ):
            return web.Response(status=403)
        ws = web.WebSocketResponse(max_msg_size=1 << 20)
        await ws.prepare(request)
        async for frame in ws:
            if frame.type != WSMsgType.TEXT:
                continue
            message = json.loads(frame.data)
            if message.get("t") != "cmd":
                continue
            if message.get("kind") != "rtc.bridge.hello":
                with args.receipt.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps({"id": message["id"], "instance": args.instance})
                        + "\n"
                    )
                if message.get("kind") == "fixture.uncertain":
                    await ws.close(code=1012)
                    continue
            await ws.send_json(
                {"ch": "events", "t": "ack", "id": message["id"], "ok": True}
            )
        return ws

    async def ready(_request):
        return web.json_response({"ok": True, "instance": args.instance})

    app = web.Application()
    app.router.add_get("/ws", events)
    app.router.add_get("/health/ready", ready)
    web.run_app(app, host="127.0.0.1", port=args.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
