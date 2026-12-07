"""Detached Core access to one explicitly admitted, sidecar-owned Yjs room.

The Go room is the authoritative store. Core uses a fenced snapshot and a
conditional, governed mutation. No Python YStore, shadow mirror, live-room
broadcast, or automatic replay is involved.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Callable

import y_py as Y

from adaos.services.yjs.sidecar_authority import (
    AuthoritySnapshot,
    SidecarAuthoritySession,
    SidecarYjsAuthorityError,
)

_log = logging.getLogger(__name__)


def _open_document(snapshot: AuthoritySnapshot) -> Y.YDoc:
    doc = Y.YDoc()
    try:
        Y.apply_update(doc, snapshot.update)
    except BaseException as exc:
        doc = None
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise SidecarYjsAuthorityError(
            "sidecar_authority_snapshot_replay_failed"
        ) from None
    return doc


def _prepare_update(doc: Y.YDoc, original: bytes, vector: bytes) -> bytes | None:
    # A deletion changes the delete set without necessarily changing the
    # state vector. Do not silently lose delete-only backend mutations.
    if Y.encode_state_as_update(doc) == original:
        return None
    update = Y.encode_state_as_update(doc, vector)
    if not update or update == b"\x00\x00":
        return None
    return update


def _receipt(
    session: SidecarAuthoritySession,
    update: bytes,
    *,
    roots: list[str],
    owner: str,
    source: str,
    channel: str,
    callback: Callable[[dict[str, Any]], None] | None,
) -> None:
    # The ACK is already authoritative and durable. Notification failures
    # must not turn a committed mutation into a retryable failure. The local
    # shadow write listener must not receive sidecar-owned mutations.
    try:
        from adaos.services.yjs.load_mark import record_write_update

        record_write_update(
            session.webspace_id,
            total_bytes=len(update),
            root_names=roots,
            now_ts=time.time(),
            source=source,
            owner=owner,
            channel=channel,
        )
    except Exception:
        _log.debug("sidecar authority load-mark notification failed")
    if callback is not None:
        try:
            callback(
                {
                    "webspace_id": session.webspace_id,
                    "update_bytes": len(update),
                    "source": source,
                    "owner": owner,
                    "channel": channel,
                    "root_names": roots,
                    "live_room": False,
                    "persisted": True,
                    "authority": "sidecar",
                    "authority_generation": session.generation,
                }
            )
        except Exception:
            _log.debug("sidecar authority mutation callback failed")


@contextmanager
def sidecar_ydoc(
    session: SidecarAuthoritySession,
    *,
    read_only: bool,
    roots: list[str],
    owner: str,
    source: str,
    channel: str,
    governed: bool,
    callback: Callable[[dict[str, Any]], None] | None,
):
    snapshot = session.snapshot()
    doc = _open_document(snapshot)
    try:
        original = Y.encode_state_as_update(doc) if not read_only else b""
        vector = Y.encode_state_vector(doc) if not read_only else b""
        yield doc
        if read_only:
            return
        update = _prepare_update(doc, original, vector)
        if not update:
            return
        if not governed:
            from adaos.services.yjs.governance import govern_primary_doc_write_sync

            if not govern_primary_doc_write_sync(
                webspace_id=session.webspace_id,
                owner=owner,
                root_names=roots,
                path=",".join(roots) or "primary_shared_doc",
                source=source,
                channel=channel,
                update_bytes=len(update),
            ):
                raise SidecarYjsAuthorityError("sidecar_authority_governance_denied")
        session.apply(snapshot, update)
        _receipt(
            session,
            update,
            roots=roots,
            owner=owner,
            source=source,
            channel=channel,
            callback=callback,
        )
    finally:
        doc = None


@asynccontextmanager
async def async_sidecar_ydoc(
    session: SidecarAuthoritySession,
    *,
    read_only: bool,
    roots: list[str],
    owner: str,
    source: str,
    channel: str,
    governed: bool,
    callback: Callable[[dict[str, Any]], None] | None,
):
    snapshot = await asyncio.to_thread(session.snapshot)
    doc = _open_document(snapshot)
    try:
        original = Y.encode_state_as_update(doc) if not read_only else b""
        vector = Y.encode_state_vector(doc) if not read_only else b""
        yield doc
        if read_only:
            return
        update = _prepare_update(doc, original, vector)
        if not update:
            return
        if not governed:
            from adaos.services.yjs.governance import govern_primary_doc_write

            if not await govern_primary_doc_write(
                webspace_id=session.webspace_id,
                owner=owner,
                root_names=roots,
                path=",".join(roots) or "primary_shared_doc",
                source=source,
                channel=channel,
                update_bytes=len(update),
            ):
                raise SidecarYjsAuthorityError("sidecar_authority_governance_denied")
        # Never replay after an ambiguous ACK, including cancellation. Wait
        # for an admitted local mutation to resolve before releasing it.
        task = asyncio.create_task(asyncio.to_thread(session.apply, snapshot, update))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            else:
                _receipt(
                    session,
                    update,
                    roots=roots,
                    owner=owner,
                    source=source,
                    channel=channel,
                    callback=callback,
                )
            raise
        _receipt(
            session,
            update,
            roots=roots,
            owner=owner,
            source=source,
            channel=channel,
            callback=callback,
        )
    finally:
        doc = None
