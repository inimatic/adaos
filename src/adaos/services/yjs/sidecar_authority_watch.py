"""Bounded reconciliation of committed sidecar room changes into Core listeners.

Notifications are derived from the durable Yjs state, not from a second
Python writer. After a Core restart a full idempotent snapshot is reconciled;
subsequent notifications carry a CRDT delta, including delete sets.
"""

from __future__ import annotations

import asyncio
import logging

import y_py as Y

from adaos.services.yjs.sidecar_authority import (
    _eligible_webspaces,
    select_sidecar_authority,
)

_log = logging.getLogger(__name__)


def _delta(snapshot: bytes, previous_vector: bytes | None) -> bytes:
    if previous_vector is None:
        return snapshot
    doc = Y.YDoc()
    try:
        Y.apply_update(doc, snapshot)
        return Y.encode_state_as_update(doc, previous_vector)
    finally:
        doc = None


class SidecarAuthorityWatcher:
    def __init__(self):
        self._seen: dict[str, tuple[int, str, bytes]] = {}

    async def poll_once(self) -> None:
        from adaos.services.runtime_identity import (
            runtime_shared_state_write_authorized,
        )
        from adaos.services.yjs.store import notify_sidecar_authority_snapshot

        if not runtime_shared_state_write_authorized():
            return
        eligible = sorted(_eligible_webspaces())[:64]
        for webspace in list(self._seen):
            if webspace not in eligible:
                self._seen.pop(webspace, None)
        for webspace in eligible:
            try:
                authority = await asyncio.to_thread(select_sidecar_authority, webspace)
                if authority is None:
                    self._seen.pop(webspace, None)
                    continue
                previous = self._seen.get(webspace)
                if (
                    previous
                    and previous[0] == authority.generation
                    and authority.snapshot_sha256_hint == previous[1]
                ):
                    continue
                snapshot = await asyncio.to_thread(authority.snapshot)
                if previous and previous[:2] == (authority.generation, snapshot.sha256):
                    continue
                previous_vector = (
                    previous[2]
                    if previous and previous[0] == authority.generation
                    else None
                )
                update = await asyncio.to_thread(
                    _delta, snapshot.update, previous_vector
                )
                if update and update != b"\x00\x00":
                    notify_sidecar_authority_snapshot(
                        webspace,
                        update,
                        generation=authority.generation,
                        full_snapshot=previous_vector is None,
                    )
                self._seen[webspace] = (
                    authority.generation,
                    snapshot.sha256,
                    snapshot.state_vector,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Neither a stale cached store nor an unavailable authority
                # can produce a current notification.
                _log.debug(
                    "sidecar authority observation unavailable: %s", type(exc).__name__
                )

    async def run(self) -> None:
        while True:
            await self.poll_once()
            await asyncio.sleep(2)
