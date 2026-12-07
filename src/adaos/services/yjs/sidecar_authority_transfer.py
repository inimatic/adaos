"""Explicit supervisor-reserved, offline, recoverable Python/Go handoff.

Planning is read-only. Applying a transfer stops the managed Core via its
authenticated maintenance reservation; a failed/uncertain transfer leaves
that reservation intact rather than starting a potentially stale writer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request

from adaos.services.artifact_pipeline.storage import atomic_write_bytes
from adaos.services.runtime_paths import current_authority_state_dir
from adaos.services.runtime_topology import supervisor_base_from_env
from adaos.services.yjs.sidecar_authority import (
    _CONTROL_OPENER,
    _control_url,
    SidecarYjsAuthorityError,
)

MAX_SNAPSHOT = 64 << 20


class TransferControl:
    def __init__(self, token: str | None = None):
        self.token = str(token or os.getenv("ADAOS_TOKEN") or "").strip()
        if not self.token:
            raise SidecarYjsAuthorityError("authority_control_token_missing")
        control = urlsplit(_control_url("status", ""))
        supervisor = urlsplit(supervisor_base_from_env())
        if (
            supervisor.scheme != "http"
            or supervisor.hostname not in {"127.0.0.1", "localhost", "::1"}
            or supervisor.username
            or supervisor.password
            or supervisor.path not in {"", "/"}
            or supervisor.query
            or supervisor.fragment
        ):
            raise SidecarYjsAuthorityError("invalid_supervisor_control_url")
        self.control_base = urlunsplit(control._replace(path="", query="", fragment=""))
        self.supervisor_base = urlunsplit(
            supervisor._replace(path="", query="", fragment="")
        )

    def _request(
        self,
        base,
        path,
        *,
        data=None,
        headers=None,
        expected=200,
        limit=1 << 20,
        timeout=5,
    ):
        request = Request(
            base + path,
            data=data,
            method="GET" if data is None else "POST",
            headers={"X-AdaOS-Token": self.token, **(headers or {})},
        )
        try:
            with _CONTROL_OPENER.open(request, timeout=timeout) as response:
                if response.status != expected:
                    raise SidecarYjsAuthorityError(
                        "authority_transfer_response_rejected"
                    )
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise SidecarYjsAuthorityError("authority_transfer_response_limit")
                return raw, response.headers
        except SidecarYjsAuthorityError:
            raise
        except Exception as exc:
            # A lost ACK can leave a durable transition. Never retry a commit
            # blindly or include the authenticated request in the error.
            raise SidecarYjsAuthorityError(
                f"authority_transfer_outcome_unknown:{type(exc).__name__}"
            ) from None

    def _json(self, base, path, payload=None, timeout=5):
        raw, _ = self._request(
            base,
            path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise SidecarYjsAuthorityError("authority_transfer_invalid_response")
        return value

    def status(self, room):
        return self._json(
            self.control_base,
            "/v1/yjs-authority/status?" + urlencode({"webspace": room}),
        )

    def begin(self, room):
        return self._json(
            self.supervisor_base,
            "/api/supervisor/yjs-authority-handoff/begin",
            {"webspace_id": room},
            timeout=60,
        )

    def seed(self, room, snapshot):
        raw, _ = self._request(
            self.control_base,
            "/v1/yjs-shadow/update",
            data=snapshot,
            headers={
                "Content-Type": "application/octet-stream",
                "X-AdaOS-Webspace-ID": room,
                "X-AdaOS-Yjs-Mode": "seed",
            },
            expected=202,
            timeout=15,
        )
        if json.loads(raw).get("accepted") is not True:
            raise SidecarYjsAuthorityError("authority_seed_rejected")

    def transition(self, payload):
        value = self._json(
            self.control_base, "/v1/yjs-authority/transition", payload, timeout=15
        )
        if value.get("accepted") is not True or not isinstance(
            value.get("record"), dict
        ):
            raise SidecarYjsAuthorityError("authority_transition_rejected")
        return value["record"]

    def prepared_snapshot(self, room):
        return self._request(
            self.control_base,
            "/v1/yjs-shadow/snapshot?" + urlencode({"webspace": room}),
            limit=MAX_SNAPSHOT,
            timeout=15,
        )[0]

    def end(self, reservation, resume):
        return self._json(
            self.supervisor_base,
            "/api/supervisor/yjs-authority-handoff/end",
            {"reservation_id": reservation, "resume_runtime": resume},
            timeout=60,
        )


def _read_snapshot(path: Path) -> bytes:
    with path.open("rb") as handle:
        raw = handle.read(MAX_SNAPSHOT + 1)
    if not raw or len(raw) > MAX_SNAPSHOT:
        raise SidecarYjsAuthorityError("offline_snapshot_missing_or_too_large")
    return raw


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def transfer_yjs_authority(
    room: str,
    target: str,
    *,
    apply: bool = False,
    resume_runtime: bool = True,
    control: Any = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,192}", room)
        or room in {".", ".."}
        or target not in {"python", "sidecar"}
    ):
        raise ValueError("invalid_authority_transfer_target")
    root = Path(state_dir or current_authority_state_dir()).resolve()
    source = root / "ystores" / (room + ".ysnap")
    control = control or TransferControl()
    status = control.status(room)
    record = status.get("record") or {}
    if record.get("webspace_id") != room:
        raise SidecarYjsAuthorityError("authority_transfer_room_mismatch")
    if not apply:
        return {
            "ok": True,
            "mode": "plan",
            "webspace_id": room,
            "owner": record.get("owner"),
            "target_owner": target,
            "authority_state": record.get("state"),
            "generation": record.get("generation"),
            "requires_offline_reservation": True,
            "would_stop_core": True,
        }
    reservation = None
    reservation_attempted = False
    recovery_ref = None
    try:
        reservation_attempted = True
        guard = control.begin(room)
        if (
            guard.get("ok") is not True
            or guard.get("state") != "offline"
            or guard.get("webspace_id") != room
        ):
            raise SidecarYjsAuthorityError("offline_reservation_not_admitted")
        reservation = guard.get("reservation_id")
        if not isinstance(reservation, str) or not reservation:
            raise SidecarYjsAuthorityError("offline_reservation_missing")
        status = control.status(room)
        record = status.get("record") or {}
        if record.get("owner") == target and record.get("state") == "stable":
            result = control.end(reservation, resume_runtime)
            return {
                "ok": True,
                "webspace_id": room,
                "owner": target,
                "generation": record["generation"],
                "unchanged": True,
                "runtime_resumed": result.get("runtime_resumed"),
            }
        if record.get("state") == "preparing":
            if (
                record.get("target_owner") != target
                or record.get("handoff_reservation_id") != reservation
            ):
                raise SidecarYjsAuthorityError("different_authority_handoff_pending")
            prepared = record
        else:
            if record.get("state") != "stable":
                raise SidecarYjsAuthorityError("authority_not_stable")
            if target == "sidecar":
                # The offline Python snapshot is the source. Seed the
                # non-authoritative shadow before asking Go to fence it.
                control.seed(room, _read_snapshot(source))
                status = control.status(room)
                record = status["record"]
            shadow = status.get("room") or {}
            prepared = control.transition(
                {
                    "action": "prepare",
                    "webspace_id": room,
                    "target_owner": target,
                    "expected_generation": record["generation"],
                    "expected_state_vector_base64": shadow["state_vector_base64"],
                    "expected_snapshot_sha256": shadow["snapshot_sha256"],
                    "reservation_id": reservation,
                }
            )
        if target == "python":
            snapshot = control.prepared_snapshot(room)
            if _digest(snapshot) != prepared.get("prepared_snapshot_sha256"):
                raise SidecarYjsAuthorityError("prepared_snapshot_changed")
            old = _read_snapshot(source) if source.exists() else None
            if shutil.disk_usage(root).free < (8 << 30) + len(snapshot) + (
                len(old) if old else 0
            ):
                raise SidecarYjsAuthorityError("authority_transfer_storage_reserve")
            if old and old != snapshot:
                digest = hashlib.sha256(old).hexdigest()
                identity = hashlib.sha256(room.encode()).hexdigest()
                backup = (
                    root
                    / "private_recovery"
                    / "yjs"
                    / f"authority-transfer.{identity}.{digest}.ysnap"
                )
                if not backup.exists():
                    atomic_write_bytes(backup, old)
                if _digest(_read_snapshot(backup)) != _digest(old):
                    raise SidecarYjsAuthorityError("authority_transfer_backup_readback")
                recovery_ref = f"ystore:{identity}:{digest}"
            atomic_write_bytes(source, snapshot)
            if _digest(_read_snapshot(source)) != prepared.get(
                "prepared_snapshot_sha256"
            ):
                raise SidecarYjsAuthorityError("authority_transfer_target_readback")
        # Refresh Supervisor's durable offline evidence before the commit,
        # using the same reservation and never starting another writer.
        refreshed = control.begin(room)
        if refreshed.get("reservation_id") != reservation:
            raise SidecarYjsAuthorityError("offline_reservation_changed")
        committed = control.transition(
            {
                "action": "commit",
                "webspace_id": room,
                "handoff_id": prepared["handoff_id"],
                "reservation_id": reservation,
            }
        )
        if committed.get("owner") != target or committed.get("state") != "stable":
            raise SidecarYjsAuthorityError("authority_commit_not_verified")
        result = control.end(reservation, resume_runtime)
        return {
            "ok": True,
            "webspace_id": room,
            "owner": target,
            "generation": committed["generation"],
            "runtime_resumed": result.get("runtime_resumed"),
            "recovery_ref": recovery_ref,
        }
    except Exception as exc:
        return {
            "ok": False,
            "webspace_id": room,
            "target_owner": target,
            # A failed or lost begin response may already have persisted
            # the reservation. Do not report that Core is free to start.
            "reservation_retained": True
            if reservation
            else (None if reservation_attempted else False),
            "reservation_id": reservation,
            "recovery_ref": recovery_ref,
            "error": str(exc)
            if isinstance(exc, SidecarYjsAuthorityError)
            else type(exc).__name__,
        }
