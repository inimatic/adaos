from __future__ import annotations

import base64
import asyncio
import hashlib

import pytest
import y_py as Y

from adaos.services.yjs.sidecar_authority_transfer import transfer_yjs_authority
from adaos.services.yjs import sidecar_authority_checkpoint as checkpoint
from adaos.services.yjs.sidecar_authority import SidecarYjsAuthorityError


def snapshot(value):
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("data").set(txn, "value", value)
    return Y.encode_state_as_update(doc)


class Control:
    def __init__(self, source):
        self.source = source
        self.owner = "sidecar"
        self.state = "stable"
        self.generation = 2
        self.reserved = False
        self.fail_commit = False
        self.target = None
        self.begin_total = 0

    @staticmethod
    def digest(data):
        return "sha256:" + hashlib.sha256(data).hexdigest()

    def status(self, room):
        doc = Y.YDoc()
        Y.apply_update(doc, self.source)
        record = {
            "webspace_id": room,
            "owner": self.owner,
            "state": self.state,
            "generation": self.generation,
        }
        if self.state == "preparing":
            record.update(
                target_owner=self.target,
                handoff_id="handoff",
                handoff_reservation_id="reservation",
                prepared_snapshot_sha256=self.digest(self.source),
            )
        return {
            "record": record,
            "room": {
                "snapshot_sha256": self.digest(self.source),
                "state_vector_base64": base64.b64encode(
                    Y.encode_state_vector(doc)
                ).decode(),
            },
        }

    def begin(self, room):
        self.begin_total += 1
        self.reserved = True
        return {
            "ok": True,
            "state": "offline",
            "webspace_id": room,
            "reservation_id": "reservation",
        }

    def seed(self, room, raw):
        assert self.owner == "python" and self.reserved
        self.source = raw

    def transition(self, payload):
        assert self.reserved and payload["reservation_id"] == "reservation"
        if payload["action"] == "prepare":
            self.target = payload["target_owner"]
            self.state = "preparing"
        else:
            if self.fail_commit:
                raise RuntimeError("fixture commit unavailable")
            self.owner = self.target
            self.generation += 1
            self.state = "stable"
        return self.status(payload["webspace_id"])["record"]

    def prepared_snapshot(self, room):
        assert self.state == "preparing"
        return self.source

    def end(self, reservation, resume):
        assert self.state == "stable"
        self.reserved = False
        return {"runtime_resumed": resume}


def test_offline_transfer_plan_has_no_side_effect_and_rollback_preserves_previous_snapshot(
    tmp_path, monkeypatch
):
    import shutil

    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: shutil._ntuple_diskusage(32 << 30, 8 << 30, 24 << 30),
    )
    old, new = snapshot("old"), snapshot("new")
    source = tmp_path / "ystores" / "canary.ysnap"
    source.parent.mkdir()
    source.write_bytes(old)
    control = Control(new)
    plan = transfer_yjs_authority(
        "canary", "python", control=control, state_dir=tmp_path
    )
    assert plan["mode"] == "plan" and control.begin_total == 0
    result = transfer_yjs_authority(
        "canary", "python", apply=True, control=control, state_dir=tmp_path
    )
    assert result["ok"] and result["owner"] == "python" and result["generation"] == 3
    assert source.read_bytes() == new
    assert result["recovery_ref"]
    assert [
        p.read_bytes() for p in (tmp_path / "private_recovery" / "yjs").glob("*.ysnap")
    ] == [old]
    # Transfer back using that exact offline source, not the old shadow.
    newer = snapshot("python newest")
    source.write_bytes(newer)
    result = transfer_yjs_authority(
        "canary", "sidecar", apply=True, control=control, state_dir=tmp_path
    )
    assert result["ok"] and control.source == newer and control.owner == "sidecar"


def test_failed_offline_commit_retains_reservation_and_reconciles_same_handoff(
    tmp_path, monkeypatch
):
    import shutil

    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: shutil._ntuple_diskusage(32 << 30, 8 << 30, 24 << 30),
    )
    control = Control(snapshot("commit candidate"))
    control.fail_commit = True
    result = transfer_yjs_authority(
        "canary", "python", apply=True, control=control, state_dir=tmp_path
    )
    assert not result["ok"] and result["reservation_retained"]
    assert control.reserved and control.state == "preparing"
    control.fail_commit = False
    result = transfer_yjs_authority(
        "canary", "python", apply=True, control=control, state_dir=tmp_path
    )
    assert result["ok"] and control.owner == "python" and not control.reserved


def test_final_checkpoint_freezes_only_quiescent_room_and_admits_only_verified_backup(
    monkeypatch,
):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "canary,other")
    monkeypatch.setattr(checkpoint, "_frozen", set())
    monkeypatch.setattr(checkpoint, "_active", {})

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        @checkpoint.track_store_operation(lambda room, *a, **k: room)
        async def write(room):
            entered.set()
            await release.wait()

        @checkpoint.track_store_operation(
            lambda room, *a, **k: room, checkpoint_backup=True
        )
        async def backup(room, *, expected_checkpoint=None):
            return True

        pending = asyncio.create_task(write("canary"))
        await entered.wait()
        assert not checkpoint.freeze_for_checkpoint("canary")
        release.set()
        await pending
        assert checkpoint.freeze_for_checkpoint("canary")
        with pytest.raises(SidecarYjsAuthorityError, match="checkpoint_frozen"):
            await write("canary")
        with pytest.raises(SidecarYjsAuthorityError, match="checkpoint_frozen"):
            await backup("canary", expected_checkpoint="fingerprint")
        with checkpoint.final_checkpoint_backup("canary"):
            assert await backup("canary", expected_checkpoint="fingerprint")
            with pytest.raises(SidecarYjsAuthorityError, match="checkpoint_frozen"):
                await write("canary")
        await write("other")

    asyncio.run(run())


def test_final_checkpoint_receipt_binds_exact_snapshot_and_runtime(
    tmp_path, monkeypatch
):
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    root = tmp_path / "state"
    room = "canary"
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", room)
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "retiring-core")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setattr(checkpoint, "_frozen", {room})
    monkeypatch.setattr("adaos.services.runtime_paths.current_state_dir", lambda: root)
    monkeypatch.setattr(
        "adaos.services.runtime_paths.current_authority_state_dir", lambda: root
    )
    source = root / "ystores" / (room + ".ysnap")
    source.parent.mkdir(parents=True)
    source.write_bytes(snapshot("verified"))
    monkeypatch.setattr(
        "adaos.services.yjs.store.ystore_path_for_webspace", lambda _room: source
    )
    guard = {
        "schema": "adaos.yjs.authority.offline-reservation.v1",
        "state": "draining",
        "reservation_id": "reserve-1",
        "webspace_id": room,
        "source_owner": "python",
        "source_generation": 1,
        "source_runtime_instance_id": "retiring-core",
    }
    atomic_write_json(root / "supervisor" / "yjs-authority-handoff.json", guard)
    assert checkpoint.retiring_reservation(room) == guard
    checkpoint.write_checkpoint_receipt(room, guard)
    assert checkpoint.verify_checkpoint_receipt(
        root, guard
    ) == checkpoint.snapshot_digest(source)
    with pytest.raises(SidecarYjsAuthorityError, match="receipt_missing"):
        checkpoint.verify_checkpoint_receipt(root, {**guard, "source_generation": 2})
    source.write_bytes(snapshot("changed"))
    with pytest.raises(SidecarYjsAuthorityError, match="checkpoint_changed"):
        checkpoint.verify_checkpoint_receipt(root, guard)
