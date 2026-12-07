from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class SidecarYjsAuthorityError(RuntimeError):
    """Authority unavailable, fenced, or inconsistent. Never fall back to local writes."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_CONTROL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect(),
)
_MAX_JSON_BYTES = 1 << 20
_MAX_SNAPSHOT_BYTES = 64 << 20
_MAX_UPDATE_BYTES = 8 << 20


def _eligible_webspaces() -> set[str]:
    raw = str(os.getenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES") or "")
    return {
        value.strip()
        for value in raw.replace(";", ",").split(",")
        if value.strip()
    }


def sidecar_authority_eligible(webspace_id: str) -> bool:
    if (str(webspace_id or "").strip() or "default") not in _eligible_webspaces():
        return False
    # An isolated Trial has its own Python state. A node-authority canary must
    # not silently replace that document with the production room.
    try:
        from adaos.services.agent_context import get_ctx
        ctx = get_ctx()
        authority_dir = getattr(ctx, "authority_state_dir", None)
        if authority_dir is not None:
            local = os.path.normcase(os.path.abspath(ctx.paths.state_dir()))
            authority = os.path.normcase(os.path.abspath(authority_dir))
            if local != authority:
                return False
    except RuntimeError:
        pass
    return True


def _control_url(operation: str, webspace_id: str) -> str:
    raw = str(
        os.getenv("ADAOS_YJS_SIDECAR_AUTHORITY_CONTROL_URL")
        or "http://127.0.0.1:7426/v1/yjs-authority/status"
    ).strip()
    parsed = urllib.parse.urlparse(raw)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.path != "/v1/yjs-authority/status"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or operation not in {"status", "snapshot", "update"}
    ):
        raise SidecarYjsAuthorityError("invalid_sidecar_authority_control_url")
    query = "" if operation == "update" else urllib.parse.urlencode({"webspace": webspace_id})
    return urllib.parse.urlunparse(parsed._replace(
        path=f"/v1/yjs-authority/{operation}", query=query, fragment="",
    ))


def _control_request(
    operation: str,
    webspace_id: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    expected_status: int = 200,
    max_bytes: int = _MAX_JSON_BYTES,
    control_token: str | None = None,
) -> tuple[bytes, Any]:
    token = str(control_token or os.getenv("ADAOS_TOKEN") or "").strip()
    if not token:
        raise SidecarYjsAuthorityError("sidecar_authority_token_missing")
    request = urllib.request.Request(
        _control_url(operation, webspace_id),
        data=data,
        method="GET" if data is None else "POST",
        headers={"X-AdaOS-Token": token, **(headers or {})},
    )
    timeout_s = min(5.0, max(0.1, float(os.getenv("ADAOS_YJS_SIDECAR_AUTHORITY_TIMEOUT_S") or "0.75")))
    try:
        with _CONTROL_OPENER.open(request, timeout=timeout_s) as response:
            if int(response.status) != expected_status:
                raise SidecarYjsAuthorityError(
                    f"sidecar_authority_{operation}_{response.status}"
                )
            body = response.read(max_bytes + 1)
            if not body or len(body) > max_bytes:
                raise SidecarYjsAuthorityError("sidecar_authority_response_size")
            return body, response.headers
    except SidecarYjsAuthorityError:
        raise
    except urllib.error.HTTPError as exc:
        raise SidecarYjsAuthorityError(
            f"sidecar_authority_{operation}_{exc.code}"
        ) from None
    except Exception as exc:
        # A lost mutation acknowledgement is not an invitation to replay.
        # The caller must reconcile against a new authoritative snapshot.
        reason = "mutation_outcome_unknown" if operation == "update" else "unavailable"
        raise SidecarYjsAuthorityError(
            f"sidecar_authority_{reason}:{type(exc).__name__}"
        ) from None


def _decode_json(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise SidecarYjsAuthorityError("sidecar_authority_invalid_json") from None
    if not isinstance(payload, dict):
        raise SidecarYjsAuthorityError("sidecar_authority_invalid_payload")
    return payload


def _read_authority_record(webspace_id: str, *, control_token: str | None = None) -> dict[str, Any]:
    if control_token is None:
        body, _headers = _control_request("status", webspace_id)
    else:
        body, _headers = _control_request("status", webspace_id, control_token=control_token)
    payload = _decode_json(body)
    record = payload.get("record") if isinstance(payload, dict) else None
    if not isinstance(record, dict) or record.get("webspace_id") != webspace_id:
        raise SidecarYjsAuthorityError("sidecar_authority_record_missing")
    generation = record.get("generation")
    if type(generation) is not int or generation <= 0:
        raise SidecarYjsAuthorityError("sidecar_authority_invalid_generation")
    record = dict(record)
    room = payload.get("room")
    if isinstance(room, dict) and room.get("webspace_id") == webspace_id:
        digest = room.get("snapshot_sha256")
        if isinstance(digest,str) and digest.startswith("sha256:") and len(digest)==71:
            record["_snapshot_sha256_hint"] = digest
    return record


@dataclass(frozen=True)
class AuthoritySnapshot:
    update: bytes = field(repr=False)
    state_vector: bytes = field(repr=False)
    sha256: str


@dataclass(frozen=True)
class SidecarAuthoritySession:
    webspace_id: str
    generation: int
    fence: str = field(repr=False)
    snapshot_sha256_hint: str | None = None

    def _headers(self) -> dict[str, str]:
        if not sidecar_authority_eligible(self.webspace_id):
            raise SidecarYjsAuthorityError("sidecar_authority_not_eligible")
        return {
            "X-AdaOS-Webspace-ID": self.webspace_id,
            "X-AdaOS-Yjs-Generation": str(self.generation),
            "X-AdaOS-Yjs-Fence": self.fence,
        }

    def snapshot(self) -> AuthoritySnapshot:
        body, headers = _control_request(
            "snapshot", self.webspace_id,
            headers=self._headers(), max_bytes=_MAX_SNAPSHOT_BYTES,
        )
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        if (
            headers.get("X-AdaOS-Webspace-ID") != self.webspace_id
            or headers.get("X-AdaOS-Yjs-Generation") != str(self.generation)
            or headers.get("X-AdaOS-Yjs-Snapshot-SHA256") != digest
        ):
            raise SidecarYjsAuthorityError("sidecar_authority_snapshot_identity_mismatch")
        try:
            vector = base64.b64decode(headers.get("X-AdaOS-Yjs-State-Vector", ""), validate=True)
        except (ValueError, TypeError):
            raise SidecarYjsAuthorityError("sidecar_authority_snapshot_vector_invalid") from None
        if not vector:
            raise SidecarYjsAuthorityError("sidecar_authority_snapshot_vector_missing")
        return AuthoritySnapshot(body, vector, digest)

    def apply(self, snapshot: AuthoritySnapshot, update: bytes) -> dict[str, Any]:
        if not update or len(update) > _MAX_UPDATE_BYTES:
            raise SidecarYjsAuthorityError("sidecar_authority_update_size")
        body, _headers = _control_request(
            "update", self.webspace_id, data=update, expected_status=202,
            headers={
                **self._headers(),
                "Content-Type": "application/octet-stream",
                "X-AdaOS-Yjs-Expected-Snapshot-SHA256": snapshot.sha256,
            },
        )
        payload = _decode_json(body)
        result = payload.get("result")
        if (
            payload.get("schema") != "adaosd.yjs.authority.mutation.v1"
            or payload.get("accepted") is not True
            or not isinstance(result, dict)
            or result.get("webspace_id") != self.webspace_id
        ):
            raise SidecarYjsAuthorityError("sidecar_authority_mutation_outcome_unknown")
        return result


def select_sidecar_authority(webspace_id: str) -> SidecarAuthoritySession | None:
    """Return the committed room owner, without accepting unknown/transient state."""
    target = str(webspace_id or "").strip() or "default"
    if not sidecar_authority_eligible(target):
        return None
    record = _read_authority_record(target)
    owner = str(record.get("owner") or "").strip().lower()
    state = str(record.get("state") or "").strip().lower()
    if owner == "python" and state == "stable":
        return None
    fence = record.get("fence_token")
    if owner == "sidecar" and state == "stable" and isinstance(fence, str) and fence:
        return SidecarAuthoritySession(target, record["generation"], fence,record.get("_snapshot_sha256_hint"))
    raise SidecarYjsAuthorityError("sidecar_authority_not_stable")


def assert_python_workspace_lifecycle_owner(webspace_id: str) -> None:
    """Deletion/reset is an authority operation, not an ordinary CRDT edit."""
    if not sidecar_authority_eligible(webspace_id):
        return
    from adaos.services.yjs.sidecar_authority_checkpoint import python_room_frozen
    if python_room_frozen(webspace_id) or select_sidecar_authority(webspace_id) is not None:
        raise SidecarYjsAuthorityError("workspace_lifecycle_requires_authority_handoff")


async def assert_python_yjs_write_authority(webspace_id: str) -> None:
    target = str(webspace_id or "").strip() or "default"
    if not sidecar_authority_eligible(target):
        return
    from adaos.services.yjs.sidecar_authority_checkpoint import python_room_frozen

    if python_room_frozen(target):
        raise SidecarYjsAuthorityError("python_room_checkpoint_frozen")
    record = await asyncio.to_thread(_read_authority_record, target)
    owner = str(record.get("owner") or "").strip().lower()
    state = str(record.get("state") or "").strip().lower()
    if owner != "python" or state != "stable":
        generation = int(record.get("generation") or 0)
        raise SidecarYjsAuthorityError(
            f"python_yjs_write_fenced:{target}:{owner or 'unknown'}:"
            f"{state or 'unknown'}:generation={generation}"
        )
