"""Bounded Yjs handshake responses without trusting foreign room clocks."""

from __future__ import annotations

import hashlib
from typing import Any


class SyncReplayBudget:
    """A mismatched connection gets one full replay, never a replay loop."""

    def __init__(self) -> None:
        self.full_replays = 0
        self.last_mismatch: dict[str, int] = {}

    def admit(self, mode: str) -> bool:
        if not mode.endswith("_full"):
            return True
        self.full_replays += 1
        return self.full_replays <= 1

    def evidence(self) -> dict[str, int]:
        # Aggregate sizes/counts only; never retain a peer's CRDT clocks.
        return {"full_replay_attempts": self.full_replays, **self.last_mismatch}


def _read_uint(value: bytes, offset: int, field: str) -> tuple[int, int]:
    result = 0
    for shift in range(0, 56, 7):
        if offset >= len(value):
            raise ValueError(f"truncated_{field}")
        byte = value[offset]
        offset += 1
        result |= (byte & 127) << shift
        if not byte & 128:
            return result, offset
    raise ValueError(f"oversized_{field}_integer")


def decode_state_vector(value: bytes) -> dict[int, int]:
    count, offset = _read_uint(value, 0, "state_vector")
    if count > 100_000 or count * 2 > len(value):
        raise ValueError("oversized_state_vector")
    result: dict[int, int] = {}
    for _ in range(count):
        client, offset = _read_uint(value, offset, "state_vector")
        clock, offset = _read_uint(value, offset, "state_vector")
        if client in result:
            raise ValueError("duplicate_state_vector_client")
        result[client] = clock
    if offset != len(value):
        raise ValueError("trailing_state_vector_bytes")
    return result


def _canonical_checkpoint_deletions(update: bytes) -> bytes:
    """Order native V1 delete-set clients while retaining their exact clock ranges."""
    structs, offset = _read_uint(update, 0, "checkpoint_delete_set")
    if structs:
        raise ValueError("checkpoint_delete_set_contains_structs")
    count, offset = _read_uint(update, offset, "checkpoint_delete_set")
    header = update[:offset]
    entries: dict[int, bytes] = {}
    for _ in range(count):
        start = offset
        client, offset = _read_uint(update, offset, "checkpoint_delete_set")
        ranges, offset = _read_uint(update, offset, "checkpoint_delete_set")
        if client in entries:
            raise ValueError("duplicate_checkpoint_delete_set_client")
        for _ in range(ranges):
            _, offset = _read_uint(update, offset, "checkpoint_delete_set")  # range start
            _, offset = _read_uint(update, offset, "checkpoint_delete_set")  # range length
        entries[client] = update[start:offset]
    if offset != len(update):
        raise ValueError("trailing_checkpoint_delete_set_bytes")
    return header + b"".join(entries[client] for client in sorted(entries))


def document_checkpoint_fingerprint(ydoc: Any) -> str:
    """Fingerprint clocks and deletions on the thread that owns the document."""
    import y_py as Y

    vector = Y.encode_state_vector(ydoc)
    clocks = sorted(decode_state_vector(vector).items())
    # With its own state vector the document emits its delete set without the
    # preceding structs. The native encoder emits clients in hash map order,
    # which can change when a fresh document replays the same updates.
    deletes = _canonical_checkpoint_deletions(Y.encode_state_as_update(ydoc, vector))
    return hashlib.sha256(repr(clocks).encode("ascii") + b"\0" + deletes).hexdigest()


def encode_server_sync_update(
    ydoc: Any, client_vector: bytes, *, replay_budget: SyncReplayBudget | None = None,
) -> tuple[bytes | None, str]:
    """Use a diff only for clocks belonging to the current server document.

    Foreign or future clocks can panic older yrs encoders after compaction.
    Sanitize foreign entries before native encoding: an old client may retain
    them indefinitely, so their presence must not force repeated full replays.
    Equal vectors still need the delete set:
    deletions do not advance a Yjs state vector, so an empty fabricated update
    would lose deletes. Let yrs encode that small diff as well.
    """
    import y_py as Y

    def full_replay(mode: str, **counts: int) -> tuple[bytes | None, str]:
        if replay_budget is not None:
            replay_budget.last_mismatch = {
                "client_vector_bytes": len(client_vector),
                "server_vector_bytes": len(server_vector),
                **counts,
            }
            if not replay_budget.admit(mode):
                return None, mode
        return Y.encode_state_as_update(ydoc), mode

    server_vector = Y.encode_state_vector(ydoc)
    try:
        client = decode_state_vector(client_vector)
        server = decode_state_vector(server_vector)
    except ValueError:
        return full_replay("invalid_vector_full")
    if any(clock > server[client_id] for client_id, clock in client.items() if client_id in server):
        return full_replay(
            "foreign_generation_full",
            client_clock_count=len(client),
            server_clock_count=len(server),
            foreign_clock_count=sum(client_id not in server for client_id in client),
            ahead_clock_count=sum(clock > server[client_id] for client_id, clock in client.items() if client_id in server),
        )
    if any(client_id not in server for client_id in client):
        known = {client_id: clock for client_id, clock in client.items() if client_id in server}
        encoded = bytearray()

        def uint(number: int) -> None:
            while number > 127:
                encoded.append((number & 127) | 128)
                number >>= 7
            encoded.append(number)

        uint(len(known))
        for client_id, clock in known.items():
            uint(client_id)
            uint(clock)
        return Y.encode_state_as_update(ydoc, bytes(encoded)), "sanitized_diff"
    return Y.encode_state_as_update(ydoc, client_vector), "diff"
