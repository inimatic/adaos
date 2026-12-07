from __future__ import annotations

import json
import base64
import hashlib
from urllib.parse import urlparse
from unittest.mock import patch

import pytest
import y_py as Y

from adaos.services.yjs.sidecar_authority import (
    SidecarYjsAuthorityError,
    assert_python_yjs_write_authority,
    select_sidecar_authority,
)


class _Response:
    def __init__(self, payload: dict | bytes, status: int = 200, headers=None):
        self.status = status
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int) -> bytes:
        return self._body


@pytest.mark.asyncio
async def test_python_authority_guard_ignores_non_canary(monkeypatch):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "go-yjs-canary")
    with patch(
        "adaos.services.yjs.sidecar_authority._CONTROL_OPENER.open",
        side_effect=AssertionError("non-canary must not query the sidecar"),
    ):
        await assert_python_yjs_write_authority("desktop")


@pytest.mark.asyncio
async def test_python_authority_guard_allows_stable_python_owner(monkeypatch):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "go-yjs-canary")
    monkeypatch.setenv("ADAOS_TOKEN", "authority-token")
    response = _Response(
        {
            "record": {
                "webspace_id": "go-yjs-canary",
                "owner": "python",
                "state": "stable",
                "generation": 1,
            }
        }
    )
    with patch(
        "adaos.services.yjs.sidecar_authority._CONTROL_OPENER.open",
        return_value=response,
    ):
        await assert_python_yjs_write_authority("go-yjs-canary")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "state"),
    (("python", "preparing"), ("sidecar", "stable"), ("sidecar", "preparing")),
)
async def test_python_authority_guard_fails_closed_after_prepare(
    monkeypatch,
    owner: str,
    state: str,
):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "go-yjs-canary")
    monkeypatch.setenv("ADAOS_TOKEN", "authority-token")
    response = _Response(
        {
            "record": {
                "webspace_id": "go-yjs-canary",
                "owner": owner,
                "state": state,
                "generation": 2,
            }
        }
    )
    with patch(
        "adaos.services.yjs.sidecar_authority._CONTROL_OPENER.open",
        return_value=response,
    ), pytest.raises(SidecarYjsAuthorityError, match="python_yjs_write_fenced"):
        await assert_python_yjs_write_authority("go-yjs-canary")


@pytest.mark.asyncio
async def test_python_authority_guard_fails_closed_when_sidecar_is_unavailable(
    monkeypatch,
):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "go-yjs-canary")
    monkeypatch.setenv("ADAOS_TOKEN", "authority-token")
    with patch(
        "adaos.services.yjs.sidecar_authority._CONTROL_OPENER.open",
        side_effect=OSError("offline"),
    ), pytest.raises(SidecarYjsAuthorityError, match="sidecar_authority_unavailable"):
        await assert_python_yjs_write_authority("go-yjs-canary")


@pytest.fixture
def authority_control(monkeypatch):
    """A fenced control contract backed by real Yjs data, no local YStore."""
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "go-yjs-canary")
    monkeypatch.setenv("ADAOS_TOKEN", "test-authority-token")
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("data").set(txn, "title", "original")
    state = {
        "snapshot": Y.encode_state_as_update(doc),
        "vector": Y.encode_state_vector(doc),
        "changes": [],
        "failure": None,
        "owner": "sidecar",
        "state": "stable",
    }
    txn = None
    doc = None

    def open_control(request, *, timeout):
        assert request.get_header("X-adaos-token") == "test-authority-token"
        assert 0.1 <= timeout <= 5.0
        operation = urlparse(request.full_url).path.rsplit("/", 1)[-1]
        if operation == "status":
            return _Response({"record": {
                "webspace_id": "go-yjs-canary", "owner": state["owner"],
                "state": state["state"], "generation": 2, "fence_token": "test-fence",
            }})
        assert request.get_header("X-adaos-yjs-generation") == "2"
        assert request.get_header("X-adaos-yjs-fence") == "test-fence"
        digest = "sha256:" + hashlib.sha256(state["snapshot"]).hexdigest()
        if operation == "snapshot":
            return _Response(state["snapshot"], headers={
                "X-AdaOS-Webspace-ID": "go-yjs-canary", "X-AdaOS-Yjs-Generation": "2",
                "X-AdaOS-Yjs-State-Vector": base64.b64encode(state["vector"]).decode(),
                "X-AdaOS-Yjs-Snapshot-SHA256": digest,
            })
        assert operation == "update"
        assert request.get_header("X-adaos-yjs-expected-snapshot-sha256") == digest
        if state["failure"] == "conflict":
            return _Response({"error": "snapshot_changed"}, status=409)
        # The fake server receives bytes only. y_py wrappers never cross threads.
        updated = Y.YDoc()
        Y.apply_update(updated, state["snapshot"])
        Y.apply_update(updated, request.data)
        state["snapshot"] = Y.encode_state_as_update(updated)
        state["vector"] = Y.encode_state_vector(updated)
        state["changes"].append(request.data)
        return _Response({
            "schema": "adaosd.yjs.authority.mutation.v1", "accepted": True,
            "result": {"webspace_id": "go-yjs-canary"},
        }, status=202)

    monkeypatch.setattr("adaos.services.yjs.sidecar_authority._CONTROL_OPENER.open", open_control)
    monkeypatch.setattr(
        "adaos.services.yjs.doc.get_ystore_for_webspace",
        lambda *_: pytest.fail("sidecar-owned room must not open Python YStore"),
    )
    return state


def test_fenced_doc_sync_reads_and_commits_without_python_store(authority_control):
    from adaos.services.yjs.doc import get_ydoc

    receipts = []
    with get_ydoc("go-yjs-canary", governed=True, write_update_callback=receipts.append) as doc:
        assert doc.get_map("data").get("title") == "original"
        with doc.begin_transaction() as txn:
            doc.get_map("data").set(txn, "title", "from Core")
    txn = None
    doc = None
    with get_ydoc("go-yjs-canary", read_only=True) as doc:
        assert doc.get_map("data").get("title") == "from Core"
    assert len(authority_control["changes"]) == 1
    assert receipts[0]["authority"] == "sidecar"
    assert receipts[0]["persisted"] is True


@pytest.mark.asyncio
async def test_fenced_doc_async_preserves_delete_only_update(authority_control):
    from adaos.services.yjs.doc import async_get_ydoc, submit_live_room_mutation

    before = authority_control["vector"]
    result = await submit_live_room_mutation(
        "go-yjs-canary",
        lambda doc, txn: doc.get_map("data").pop(txn, "title"),
        governed=True, root_names=["data"],
    )
    assert result["applied"] is True
    assert result["room_generation"] == "sidecar:2"
    assert result["changed"] is True
    assert authority_control["vector"] == before
    async with async_get_ydoc("go-yjs-canary", read_only=True, prefer_live_room=True) as doc:
        assert doc.get_map("data").get("title") is None
    assert len(authority_control["changes"]) == 1


@pytest.mark.asyncio
async def test_fenced_doc_never_replays_conflict_or_mutator_exception(authority_control):
    from adaos.services.yjs.doc import async_get_ydoc

    with pytest.raises(ValueError, match="mutation failed"):
        async with async_get_ydoc("go-yjs-canary", governed=True) as doc:
            try:
                with doc.begin_transaction() as txn:
                    doc.get_map("data").set(txn, "title", "discard")
                raise ValueError("mutation failed")
            finally:
                txn = None
                doc = None
    authority_control["failure"] = "conflict"
    with pytest.raises(SidecarYjsAuthorityError, match="update_409"):
        async with async_get_ydoc("go-yjs-canary", governed=True) as doc:
            with doc.begin_transaction() as txn:
                doc.get_map("data").set(txn, "title", "conflict")
            txn = None
            doc = None
    assert authority_control["changes"] == []


@pytest.mark.asyncio
async def test_fenced_doc_refuses_governance_denial(authority_control, monkeypatch):
    from adaos.services.yjs.doc import async_get_ydoc

    async def deny(**kwargs):
        return False

    monkeypatch.setattr("adaos.services.yjs.governance.govern_primary_doc_write", deny)
    with pytest.raises(SidecarYjsAuthorityError, match="governance_denied"):
        async with async_get_ydoc("go-yjs-canary") as doc:
            with doc.begin_transaction() as txn:
                doc.get_map("data").set(txn, "title", "denied")
            txn = None
            doc = None
    assert authority_control["changes"] == []


def test_fenced_doc_never_falls_back_during_transition(authority_control):
    from adaos.services.yjs.doc import get_ydoc

    authority_control["state"] = "preparing"
    with pytest.raises(SidecarYjsAuthorityError, match="not_stable"):
        with get_ydoc("go-yjs-canary", read_only=True):
            pytest.fail("transition is not an authoritative read")


def test_workspace_lifecycle_cannot_delete_an_independently_owned_room(authority_control):
    from adaos.services.workspaces.index import delete_workspace, reset_webspaces

    with pytest.raises(SidecarYjsAuthorityError, match="workspace_lifecycle_requires_authority_handoff"):
        delete_workspace("go-yjs-canary")
    with pytest.raises(SidecarYjsAuthorityError, match="workspace_lifecycle_requires_authority_handoff"):
        reset_webspaces([])


def test_isolated_trial_does_not_share_node_canary_authority(authority_control, tmp_path, monkeypatch):
    from adaos.services.agent_context import get_ctx

    monkeypatch.setattr(get_ctx(),"authority_state_dir",tmp_path/"other-authority-state")
    assert select_sidecar_authority("go-yjs-canary") is None


@pytest.mark.asyncio
async def test_sidecar_watcher_notifies_committed_delta_without_shadow_echo(authority_control):
    from adaos.services.yjs.doc import async_get_ydoc
    from adaos.services.yjs.sidecar_authority_watch import SidecarAuthorityWatcher
    from adaos.services.yjs.store import add_ystore_write_listener,add_ystore_write_observer
    observed, mirrored=[],[]
    remove_listener=add_ystore_write_listener(lambda ws,upd,meta:observed.append((ws,upd,meta)))
    remove_observer=add_ystore_write_observer(lambda *args:mirrored.append(args))
    watcher=SidecarAuthorityWatcher()
    try:
        await watcher.poll_once()
        await watcher.poll_once()
        assert len(observed)==1
        async with async_get_ydoc("go-yjs-canary",governed=True) as doc:
            with doc.begin_transaction() as txn:
                doc.get_map("data").pop(txn,"title")
            txn = None
            doc = None
        await watcher.poll_once()
        assert len(observed)==2
        assert observed[0][2]["full_snapshot"] is True and observed[1][2]["full_snapshot"] is False
        rebuilt=Y.YDoc()
        for _,update,_meta in observed:
            Y.apply_update(rebuilt,update)
        assert rebuilt.get_map("data").get("title") is None
        assert mirrored==[]
    finally:
        remove_listener();remove_observer()
