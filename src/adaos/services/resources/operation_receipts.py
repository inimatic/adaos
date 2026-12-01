"""Operation receipts stored atomically with an owned resource mutation."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest


class OperationIntentConflict(ValueError):
    pass


@dataclass(frozen=True)
class OperationIntent:
    identity: str
    fingerprint: str
    recovery: dict[str, Any] | None = None


def operation_intent(request: Mapping[str, Any], recovery_key: str | None = None) -> OperationIntent | None:
    key = str(request.get("idempotency_key") or "").strip()
    if not key:
        return None
    owner = {name: request.get(name) for name in ("resource_type", "actor", "subject", "delegation")}
    identity = canonical_payload_digest({**owner, "key": key})
    fingerprint = canonical_payload_digest({
        **owner,
        "record_id": str(request.get("record_id") or "").strip(),
        **{name: request.get(name) for name in (
            "operation_id", "payload", "expected_revision", "context",
        )},
    })
    recovery = {
        "key": recovery_key,
        "operation_id": request.get("operation_id"),
        "actor": deepcopy(owner["actor"]),
        "subject": deepcopy(owner["subject"]),
        "delegation": deepcopy(owner["delegation"]),
    } if recovery_key else None
    return OperationIntent(identity, fingerprint, recovery)


def operation_receipt(state: Mapping[str, Any], intent: OperationIntent | None) -> dict[str, Any] | None:
    if intent is None:
        return None
    receipt = (state.get("operation_receipts") or {}).get(intent.identity)
    if receipt is None:
        return None
    if receipt["fingerprint"] != intent.fingerprint:
        raise OperationIntentConflict("resource operation identity names a different intent")
    return deepcopy(receipt["result"])


def retain_operation_receipt(state: dict[str, Any], intent: OperationIntent | None, result: Mapping[str, Any]) -> None:
    if intent is None:
        return
    receipts = state.setdefault("operation_receipts", {})
    receipt = {"fingerprint": intent.fingerprint, "result": deepcopy(dict(result))}
    if intent.recovery:
        receipt["recovery"] = intent.recovery
    receipts[intent.identity] = receipt
    while len(receipts) > 128:
        del receipts[next(iter(receipts))]


def recover_operation_authority(state: Mapping[str, Any], recovery_key: str, operation_id: str) -> dict[str, Any] | None:
    for receipt in (state.get("operation_receipts") or {}).values():
        recovery = receipt.get("recovery")
        if recovery and recovery["key"] == recovery_key and recovery["operation_id"] == operation_id:
            return {field: deepcopy(recovery[field]) for field in ("actor", "subject", "delegation")}
    return None
