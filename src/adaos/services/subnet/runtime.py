from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from adaos.services.agent_context import get_ctx
from adaos.services.runtime_identity import runtime_transition_role
from adaos.services.subnet.link_client import get_member_link_client
from adaos.services.subnet.link_manager import get_hub_link_manager
from adaos.services.yjs.store import add_ystore_write_listener

_log = logging.getLogger("adaos.subnet.runtime")


async def start_subnet_p2p(app: Any) -> None:
    if getattr(app.state, "subnet_p2p", None):
        return

    conf = get_ctx().config
    yjs_enabled = os.getenv("ADAOS_SUBNET_YJS_REPLICATION", "1").strip().lower() not in ("0", "false", "no")

    state: dict[str, Any] = {
        "remove_ystore_listener": None,
        "member_link_start": "not_applicable",
        "sidecar_authority_watch": None,
    }

    if conf.role == "hub" and yjs_enabled:
        mgr = get_hub_link_manager()

        def _on_write(webspace_id: str, update: bytes, meta: dict[str, Any] | None = None) -> None:
            if not update:
                return
            try:
                asyncio.get_running_loop().create_task(
                    mgr.broadcast_yjs_update(
                        webspace_id=webspace_id or "default",
                        update=update,
                        origin_node_id=None,
                        metadata=meta if isinstance(meta, dict) else None,
                    )
                )
            except Exception:
                return

        state["remove_ystore_listener"] = add_ystore_write_listener(_on_write)
        from adaos.services.yjs.sidecar_authority import _eligible_webspaces
        if _eligible_webspaces():
            from adaos.services.yjs.sidecar_authority_watch import SidecarAuthorityWatcher
            state["sidecar_authority_watch"]=asyncio.create_task(
                SidecarAuthorityWatcher().run(),name="sidecar-yjs-authority-watch",
            )

    if conf.role == "member":
        if runtime_transition_role() == "candidate":
            state["member_link_start"] = "deferred_candidate"
            _log.info("candidate member runtime keeps subnet upstream passive until promotion")
        else:
            try:
                await get_member_link_client().start()
                state["member_link_start"] = "started"
            except Exception:
                state["member_link_start"] = "failed"
                _log.debug("failed to start member P2P client", exc_info=True)

    app.state.subnet_p2p = state


async def stop_subnet_p2p(app: Any) -> None:
    state = getattr(app.state, "subnet_p2p", None)
    if not state:
        return
    watcher=state.get("sidecar_authority_watch")
    if watcher is not None:
        watcher.cancel()
        await asyncio.gather(watcher,return_exceptions=True)
    try:
        rm = state.get("remove_ystore_listener")
        if rm:
            rm()
    except Exception:
        pass
    try:
        conf = get_ctx().config
        if conf.role == "member":
            await get_member_link_client().stop()
    except asyncio.CancelledError:
        # Expected during app shutdown.
        pass
    except Exception:
        pass
    try:
        app.state.subnet_p2p = None
    except Exception:
        pass
