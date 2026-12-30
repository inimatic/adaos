from __future__ import annotations

import hashlib
import hmac
import logging
import os
from queue import Empty, Full, Queue
import secrets
from threading import Lock, Thread
import time
from time import monotonic
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from adaos.domain.application import TrialAccessGrant, utc_now
from adaos.domain.application_access import (
    ApplicationAccessDecision,
    ApplicationAccessGrant,
    application_access_runtime_root,
    evaluate_application_access,
    is_high_risk_permission,
    resource_consent_roles,
)
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import InvocationEnvelope
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from adaos.services.policy.live_input_diagnostics import live_policy_input_commit_counts

from .service import ApplicationService, ApplicationServiceError
from .store import ApplicationStore, _read


class TrialAccessError(ApplicationServiceError):
    pass


class ApplicationAccessError(ApplicationServiceError):
    pass


@dataclass(frozen=True, slots=True)
class ApplicationAccessDecisionReceipt:
    """Exactly the grant input cut used by the normal evaluator."""
    decision: ApplicationAccessDecision
    grant: ApplicationAccessGrant | None
    grant_set_digest: str | None
    offer_resource_consent: bool = False


def application_grant_set_digest(grants: tuple[ApplicationAccessGrant, ...]) -> str:
    return canonical_payload_digest([
        grant.to_dict() for grant in sorted(grants, key=lambda item: item.grant_id)
    ])


def application_intent_digest(*, launch_id: str, request_id: str, tool_ref: str, input_digest: str) -> str:
    return canonical_payload_digest({
        "launch_id": launch_id, "request_id": request_id, "tool_ref": tool_ref, "input_digest": input_digest,
    })


def application_grants_for_context(
    grants: tuple[ApplicationAccessGrant, ...], *, runtime_root_ref: str, intent_digest: str | None,
) -> tuple[ApplicationAccessGrant, ...]:
    by_id = {item.grant_id: item for item in grants}
    return tuple(
        item for item in grants if item.runtime_root_ref == runtime_root_ref
        and (not item.constraints.get("intent_digest") or item.constraints["intent_digest"] == intent_digest)
        and application_consent_source_is_current(item, by_id)
    )


def application_consent_source_is_current(
    grant: ApplicationAccessGrant, grants: Mapping[str, ApplicationAccessGrant],
) -> bool:
    proof = grant.constraints.get("consent_source_grant")
    if proof is None:
        return True
    source = grants.get(proof["id"])
    return bool(source and source.status == "active" and source.revision == proof["revision"]
                and source.expires_at is None and not source.constraints.get("consent_source_grant")
                and source.application_id == grant.application_id
                and source.runtime_root_ref == grant.runtime_root_ref and source.subject_ref == grant.subject_ref
                and source.reviewed_permission_profile_digest == grant.reviewed_permission_profile_digest)


def resource_consent_can_narrow_grant(grant: ApplicationAccessGrant, resource_ref: str | None) -> bool:
    limited_fields = (
        "webspace_id", "holder_ref", "session_ref", "session_bound", "device_ref",
        "requires_trusted_device", "requires_trusted_session",
    )
    return (grant.expires_at is None and not any(grant.constraints.get(key) for key in limited_fields)
            and (not grant.partition_scope or resource_ref in grant.partition_scope)
            and (not grant.resource_scope or resource_ref in grant.resource_scope))


def record_application_permission_use(store: ApplicationStore, envelope: InvocationEnvelope) -> None:
    address = envelope.logical_target.address if envelope.logical_target is not None else None
    _defer_application_access_audit(store, {
        "action": "permission_used",
        "occurred_at": utc_now(),
        "application_id": envelope.application.application_id,
        "release_digest": envelope.application.release_digest,
        "subject_ref": envelope.principal.subject.ref(),
        "permission_id": envelope.permission_id,
        "grant_id": envelope.grant_ref,
        "invocation_id": envelope.invocation_id,
        "actor_chain": {
            "webspace_id": envelope.origin.webspace_id,
            "runtime_root_ref": envelope.application.runtime_root_ref,
            "component_ref": envelope.binding.component_ref,
            "resource_ref": address.resource_ref if address is not None else None,
            "operation_id": address.operation_id if address is not None else envelope.binding.entry_point,
        },
    })


_log = logging.getLogger("adaos.applications.access")
_DeferredAudit = tuple[Any, dict[str, Any], float]
_DEFERRED_AUDIT_QUEUE: Queue[_DeferredAudit] = Queue(maxsize=2048)
_DEFERRED_AUDIT_START_LOCK = Lock()
_DEFERRED_AUDIT_THREAD: Thread | None = None
_DEFERRED_AUDIT_STATS_LOCK = Lock()
_DEFERRED_AUDIT_STATS = {
    "enqueued_total": 0,
    "persisted_total": 0,
    "failed_total": 0,
    "inline_fallback_total": 0,
    "inline_fallback_failed_total": 0,
    "in_flight": 0,
}
_DEFERRED_AUDIT_TIMINGS: dict[str, float | None] = {
    "last_queue_wait_ms": None,
    "max_queue_wait_ms": None,
    "last_batch_persist_ms": None,
    "max_batch_persist_ms": None,
}
_DECISION_INPUT_CACHE_LOCK = Lock()
_DECISION_INPUT_CACHE: dict[
    tuple[str, str, str, str],
    tuple[tuple[tuple[str, int, int], ...], Any, tuple[Any, ...]],
] = {}
_DECISION_INPUT_CACHE_MAX = 256
_DECISION_INPUT_CACHE_STATS = {
    "hit_total": 0,
    "miss_total": 0,
    "signature_invalidation_total": 0,
    "release_invalidation_total": 0,
    "grant_collection_invalidation_total": 0,
    "grant_content_invalidation_total": 0,
    "role_invalidation_total": 0,
    "deny_invalidation_total": 0,
    "source_retry_total": 0,
    "source_unstable_total": 0,
    "eviction_total": 0,
    "prepared_owner_bypass_total": 0,
    "uncacheable_store_bypass_total": 0,
}


def decision_input_cache_diagnostics_snapshot() -> dict[str, Any]:
    """Return aggregate cache and native policy-owner counters for this process."""

    with _DECISION_INPUT_CACHE_LOCK:
        return {
            "schema": "adaos.application_access_input_cache_diagnostics.v1",
            "scope": "process",
            "capacity": _DECISION_INPUT_CACHE_MAX,
            "size": len(_DECISION_INPUT_CACHE),
            "live_policy_inputs": ["membership", "session", "approval"],
            **_DECISION_INPUT_CACHE_STATS,
            **live_policy_input_commit_counts(),
        }


def _decision_input_signature(store: Any, application_id: str, release_digest: str) -> tuple[tuple[str, int, int], ...]:
    release_path = store._release_path(application_id, release_digest)
    grant_root = Path(store.root) / "application_access_grants"
    # ApplicationStore advances this collection marker atomically with every
    # grant mutation. This keeps revocation immediately visible across
    # processes while replacing an O(all grants) filesystem walk on each tool
    # call with two bounded stats.
    paths = [release_path, grant_root / ".collection-revision.json"]
    values: list[tuple[str, int, int]] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            values.append((str(path), 0, 0))
        else:
            values.append((str(path), int(stat.st_mtime_ns), int(stat.st_size)))
    return tuple(values)


def _read_access_declarations(store: Any, application_id: str, release_digest: str):
    read = getattr(store, "get_release_access_declarations", None)
    if callable(read):
        return read(application_id, release_digest, verify_release_record=True)
    return store.get_release(application_id, release_digest)


def _policy_inputs_changed(previous_release: Any, previous_grants: tuple[Any, ...],
                           release: Any, grants: tuple[Any, ...]) -> tuple[bool, bool, bool]:
    previous = {grant.grant_id: grant for grant in previous_grants if isinstance(grant, ApplicationAccessGrant)}
    current = {grant.grant_id: grant for grant in grants if isinstance(grant, ApplicationAccessGrant)}
    former_roles = {grant_id: frozenset(grant.application_roles) for grant_id, grant in previous.items() if grant.application_roles}
    current_roles = {grant_id: frozenset(grant.application_roles) for grant_id, grant in current.items() if grant.application_roles}
    former_denies = {grant_id: frozenset(grant.explicit_denies) for grant_id, grant in previous.items() if grant.explicit_denies}
    current_denies = {grant_id: frozenset(grant.explicit_denies) for grant_id, grant in current.items() if grant.explicit_denies}
    role_declarations_changed = getattr(previous_release, "application_roles", ()) != getattr(release, "application_roles", ())
    return previous != current, role_declarations_changed or former_roles != current_roles, former_denies != current_denies


def _decision_inputs(
    store: Any,
    application_id: str,
    release_digest: str,
    subject_ref: str,
) -> tuple[Any, tuple[Any, ...]]:
    """Reuse parsed immutable policy inputs while preserving stat invalidation."""

    addressed_reader = getattr(store, "addressed_application_access_grants", None)
    if callable(addressed_reader):
        addressed = addressed_reader(application_id, subject_ref)
        if addressed is not None:
            # A prepared current grant set is verified by the owner at every
            # read. Do not retain a collection-marker based allow input cache
            # for it (the marker exists only for unprepared compatibility).
            with _DECISION_INPUT_CACHE_LOCK:
                _DECISION_INPUT_CACHE_STATS["prepared_owner_bypass_total"] += 1
            return _read_access_declarations(store, application_id, release_digest), addressed
    if not hasattr(store, "root") or not callable(getattr(store, "_release_path", None)):
        with _DECISION_INPUT_CACHE_LOCK:
            _DECISION_INPUT_CACHE_STATS["uncacheable_store_bypass_total"] += 1
        return (
            store.get_release(application_id, release_digest),
            tuple(store.list_application_access_grants(application_id, subject_ref=subject_ref)),
        )
    key = (str(store.root), application_id, release_digest, subject_ref)
    signature = _decision_input_signature(store, application_id, release_digest)
    with _DECISION_INPUT_CACHE_LOCK:
        cached = _DECISION_INPUT_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            _DECISION_INPUT_CACHE_STATS["hit_total"] += 1
            return cached[1], cached[2]
        _DECISION_INPUT_CACHE_STATS["miss_total"] += 1
        if cached is not None:
            _DECISION_INPUT_CACHE_STATS["signature_invalidation_total"] += 1
            previous_signature = cached[0]
            if len(previous_signature) > 0 and previous_signature[0] != signature[0]:
                _DECISION_INPUT_CACHE_STATS["release_invalidation_total"] += 1
            if len(previous_signature) > 1 and previous_signature[1] != signature[1]:
                _DECISION_INPUT_CACHE_STATS[
                    "grant_collection_invalidation_total"
                ] += 1
    release = store.get_release(application_id, release_digest)
    grants = tuple(
        store.list_application_access_grants(
            application_id,
            subject_ref=subject_ref,
        )
    )
    stable_signature = _decision_input_signature(store, application_id, release_digest)
    if stable_signature != signature:
        with _DECISION_INPUT_CACHE_LOCK:
            _DECISION_INPUT_CACHE_STATS["source_retry_total"] += 1
        retry_signature = stable_signature
        release = store.get_release(application_id, release_digest)
        grants = tuple(
            store.list_application_access_grants(
                application_id,
                subject_ref=subject_ref,
            )
        )
        stable_signature = _decision_input_signature(store, application_id, release_digest)
        if stable_signature != retry_signature:
            with _DECISION_INPUT_CACHE_LOCK:
                _DECISION_INPUT_CACHE_STATS["source_unstable_total"] += 1
            raise ApplicationAccessError("application_access_inputs_changed")
    changes = _policy_inputs_changed(cached[1], cached[2], release, grants) if cached is not None else None
    with _DECISION_INPUT_CACHE_LOCK:
        latest = _DECISION_INPUT_CACHE.get(key)
        if latest is not None and latest is not cached:
            return release, grants
        if changes is not None and latest is cached:
            grant_changed, roles_changed, denies_changed = changes
            _DECISION_INPUT_CACHE_STATS["grant_content_invalidation_total"] += grant_changed
            _DECISION_INPUT_CACHE_STATS["role_invalidation_total"] += roles_changed
            _DECISION_INPUT_CACHE_STATS["deny_invalidation_total"] += denies_changed
        if latest is None and len(_DECISION_INPUT_CACHE) >= _DECISION_INPUT_CACHE_MAX:
            _DECISION_INPUT_CACHE.pop(next(iter(_DECISION_INPUT_CACHE)))
            _DECISION_INPUT_CACHE_STATS["eviction_total"] += 1
        _DECISION_INPUT_CACHE[key] = (stable_signature, release, grants)
    return release, grants


def prewarm_application_access_inputs(
    store: Any,
    *,
    application_id: str,
    release_digest: str,
    subject_ref: str,
) -> dict[str, Any]:
    """Parse immutable release/grant inputs before interactive admission.

    This does not compute or cache an allow/deny decision: request-specific
    actor-chain, permission and observation checks still run for every caller.
    It only moves the content-addressed release and current grant parsing out
    of the first-paint request.
    """

    release, grants = _decision_inputs(
        store,
        str(application_id or "").strip(),
        str(release_digest or "").strip(),
        str(subject_ref or "").strip(),
    )
    return {
        "application_id": str(application_id or "").strip(),
        "release_digest": str(release_digest or "").strip(),
        "subject_ref": str(subject_ref or "").strip(),
        "grant_total": len(grants),
        "permission_profile_digest": str(
            getattr(getattr(release, "permission_profile", None), "digest", "")
            or ""
        ),
    }


def _update_deferred_application_access_audit_stats(**increments: int) -> None:
    with _DEFERRED_AUDIT_STATS_LOCK:
        for key, amount in increments.items():
            _DEFERRED_AUDIT_STATS[key] += int(amount)


def deferred_application_access_audit_queue_snapshot() -> dict[str, Any]:
    """Return process-local health counters for deferred access-audit writes."""

    worker = _DEFERRED_AUDIT_THREAD
    with _DEFERRED_AUDIT_STATS_LOCK:
        return {
            "schema": "adaos.application_access_audit_queue_diagnostics.v1",
            "scope": "process",
            "capacity": _DEFERRED_AUDIT_QUEUE.maxsize,
            "queued": _DEFERRED_AUDIT_QUEUE.qsize(),
            "in_flight": _DEFERRED_AUDIT_STATS["in_flight"],
            "worker_alive": bool(worker is not None and worker.is_alive()),
            "enqueued_total": _DEFERRED_AUDIT_STATS["enqueued_total"],
            "persisted_total": _DEFERRED_AUDIT_STATS["persisted_total"],
            "failed_total": _DEFERRED_AUDIT_STATS["failed_total"],
            "inline_fallback_total": _DEFERRED_AUDIT_STATS[
                "inline_fallback_total"
            ],
            "inline_fallback_failed_total": _DEFERRED_AUDIT_STATS[
                "inline_fallback_failed_total"
            ],
            **_DEFERRED_AUDIT_TIMINGS,
        }


def _persist_deferred_application_access_audit_batch(
    batch: list[_DeferredAudit],
) -> None:
    if not batch:
        return
    started = monotonic()
    oldest = min(enqueued_at for _, _, enqueued_at in batch)
    wait_ms = round((started - oldest) * 1000, 3)
    grouped: dict[str, tuple[Any, list[dict[str, Any]]]] = {}
    failed = 0
    for store, payload, _ in batch:
        try:
            key = str(store.root)
        except Exception:
            failed += 1
            _log.exception("deferred Application access audit store identity failed")
            continue
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = (store, [payload])
        else:
            entry[1].append(payload)
    if failed:
        _update_deferred_application_access_audit_stats(failed_total=failed)
    for store, payloads in grouped.values():
        try:
            store.append_application_access_audits(payloads)
        except Exception:
            _update_deferred_application_access_audit_stats(
                failed_total=len(payloads)
            )
            _log.exception(
                "deferred Application access audit batch failed count=%d",
                len(payloads),
            )
        else:
            _update_deferred_application_access_audit_stats(
                persisted_total=len(payloads)
            )
    persist_ms = round((monotonic() - started) * 1000, 3)
    with _DEFERRED_AUDIT_STATS_LOCK:
        _DEFERRED_AUDIT_TIMINGS.update(
            last_queue_wait_ms=wait_ms,
            max_queue_wait_ms=max(wait_ms, _DEFERRED_AUDIT_TIMINGS["max_queue_wait_ms"] or 0.0),
            last_batch_persist_ms=persist_ms,
            max_batch_persist_ms=max(persist_ms, _DEFERRED_AUDIT_TIMINGS["max_batch_persist_ms"] or 0.0),
        )


def _run_deferred_application_access_audits() -> None:
    while True:
        batch = [_DEFERRED_AUDIT_QUEUE.get()]
        _update_deferred_application_access_audit_stats(in_flight=1)
        # Collapse a first-paint fan-out into one sequence lock without adding
        # latency to the authorization decision or tool response.
        time.sleep(0.15)
        while len(batch) < 64:
            try:
                batch.append(_DEFERRED_AUDIT_QUEUE.get_nowait())
                _update_deferred_application_access_audit_stats(in_flight=1)
            except Empty:
                break
        try:
            _persist_deferred_application_access_audit_batch(batch)
        finally:
            for _ in batch:
                _DEFERRED_AUDIT_QUEUE.task_done()
            _update_deferred_application_access_audit_stats(in_flight=-len(batch))


def _defer_application_access_audit(store: Any, payload: Mapping[str, Any]) -> None:
    global _DEFERRED_AUDIT_THREAD
    with _DEFERRED_AUDIT_START_LOCK:
        if _DEFERRED_AUDIT_THREAD is None or not _DEFERRED_AUDIT_THREAD.is_alive():
            _DEFERRED_AUDIT_THREAD = Thread(
                target=_run_deferred_application_access_audits,
                name="adaos-application-access-audit",
                daemon=True,
            )
            _DEFERRED_AUDIT_THREAD.start()
    try:
        with _DEFERRED_AUDIT_STATS_LOCK:
            _DEFERRED_AUDIT_QUEUE.put_nowait((store, dict(payload), monotonic()))
            _DEFERRED_AUDIT_STATS["enqueued_total"] += 1
    except Full:
        # Audit saturation must not silently discard an authorization event.
        _update_deferred_application_access_audit_stats(
            inline_fallback_total=1
        )
        try:
            store.append_application_access_audit(payload)
        except Exception:
            _update_deferred_application_access_audit_stats(
                failed_total=1,
                inline_fallback_failed_total=1,
            )
            raise
        else:
            _update_deferred_application_access_audit_stats(persisted_total=1)


class TrialAccessService:
    """Issues and redeems bounded capability links without persisting bearer secrets."""

    def __init__(self, applications: ApplicationService) -> None:
        self.applications = applications
        self.store = applications.store

    @property
    def _issuer_key_path(self) -> Path:
        return self.store.root / "keys" / "trial-link-issuer.key"

    def _issuer_key(self) -> bytes:
        path = self._issuer_key_path
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            if path.is_file():
                key = path.read_bytes()
                if len(key) != 32:
                    raise TrialAccessError("Trial link issuer key is corrupt")
                return key
            key = secrets.token_bytes(32)
            atomic_write_bytes(path, key)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return key

    @staticmethod
    def _timestamp(value: str, *, field: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError as exc:
            raise TrialAccessError(f"{field} must be an ISO-8601 timestamp") from exc
        if parsed.tzinfo is None:
            raise TrialAccessError(f"{field} must include a timezone")
        return parsed.astimezone(timezone.utc)

    def _token(self, grant_id: str) -> str:
        digest = hmac.new(self._issuer_key(), grant_id.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"tal_{digest}"

    def _credential_path(self, grant_id: str) -> Path:
        return self.store.root / "trial_access_credentials" / f"{hashlib.sha256(grant_id.encode()).hexdigest()}.json"

    def _redemption_path(self, redemption_id: str) -> Path:
        token = hashlib.sha256(redemption_id.encode("utf-8")).hexdigest()
        return self.store.root / "trial_access_redemptions" / f"{token}.json"

    @property
    def _pending_redemption(self) -> Path:
        return self.store.root / "trial_access_redemptions" / "pending.json"

    def _finish_redemption(self) -> None:
        """Finish an admitted use under the store lock before accepting another mutation."""
        if not self._pending_redemption.is_file():
            return
        pending = _read(self._pending_redemption)
        receipt = pending["receipt"]
        updated = TrialAccessGrant.from_mapping(pending["grant"])
        current = self.store.get_grant(updated.grant_id)
        receipt_path = self._redemption_path(receipt["redemption_id"])
        stored = _read(receipt_path) if receipt_path.is_file() else None
        if stored is not None and stored != receipt:
            raise TrialAccessError("Trial redemption receipt differs from the admitted use")
        if current != updated:
            if (current.status != "active" or current.uses + 1 != updated.uses
                    or current.revision + 1 != updated.revision
                    or replace(current, uses=updated.uses, status=updated.status, revision=updated.revision) != updated):
                raise TrialAccessError("Trial grant changed during its admitted redemption")
            self.store.save_grant(updated, expected_revision=current.revision)
        if stored is None:
            atomic_write_json(receipt_path, receipt)
        self._pending_redemption.unlink()

    def issue(
        self,
        application_id: str,
        *,
        publisher_ref: str,
        recipient_subnet_ref: str,
        recipient_key_ref: str,
        scope: str,
        expires_at: str,
        allowed_zones: tuple[str, ...],
        idempotency_key: str,
        release_digest: str | None = None,
        max_uses: int = 1,
    ) -> dict[str, Any]:
        application = self.store.get_application(application_id)
        if application.publisher_ref != publisher_ref:
            raise TrialAccessError("only the Application publisher may issue Trial access")
        key = str(idempotency_key or "").strip()
        if not key:
            raise TrialAccessError("idempotency_key is required")
        identity = ":".join((application_id, publisher_ref, key))
        grant_id = "trialgrant." + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        nonce = hashlib.sha256(f"{grant_id}:nonce".encode("utf-8")).hexdigest()
        value = TrialAccessGrant(
            grant_id=grant_id,
            application_id=application_id,
            publisher_ref=publisher_ref,
            scope=scope,
            release_digest=release_digest,
            recipient_subnet_ref=recipient_subnet_ref,
            recipient_key_ref=recipient_key_ref,
            expires_at=expires_at,
            max_uses=max_uses,
            uses=0,
            nonce=nonce,
            allowed_zones=allowed_zones,
            status="active",
            revision=1,
        )
        if release_digest is not None:
            self.store.get_release(application_id, release_digest)
        token = self._token(grant_id)
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            self._finish_redemption()
            try:
                existing = self.store.get_grant(grant_id)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                expected = replace(value, issued_at=existing.issued_at, uses=existing.uses,
                                   status=existing.status, revision=existing.revision)
                if existing != expected:
                    raise TrialAccessError("idempotency key already names different Trial access")
                value = existing
            credential = {
                "schema": "adaos.application.trial_access_credential.v1",
                "grant_id": grant_id,
                "token_hash": "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "idempotency_key_hash": "sha256:"
                + hashlib.sha256(key.encode("utf-8")).hexdigest(),
                "issued_at": value.issued_at,
            }
            credential_path = self._credential_path(grant_id)
            if existing is None:
                if self._timestamp(expires_at, field="expires_at") <= datetime.now(timezone.utc):
                    raise TrialAccessError("Trial access expiry must be in the future")
                self.store.save_grant(value, expected_revision=0)
            if not credential_path.exists() and value.revision == 1 and value.status == "active":
                atomic_write_json(credential_path, credential)
            elif _read(credential_path) != credential:
                raise TrialAccessError("Trial access credential record is inconsistent")
        return {
            "grant": value.to_dict(),
            "link": f"adaos://applications/trial/{grant_id}?token={token}",
        }

    @staticmethod
    def _parse_link(link: str) -> tuple[str, str]:
        parsed = urlparse(str(link or ""))
        parts = [part for part in parsed.path.split("/") if part]
        token = (parse_qs(parsed.query).get("token") or [""])[0]
        if parsed.scheme != "adaos" or parsed.netloc != "applications" or len(parts) != 2 or parts[0] != "trial":
            raise TrialAccessError("unsupported Trial capability link")
        if not token:
            raise TrialAccessError("Trial capability token is required")
        return parts[1], token

    def resolve(
        self,
        link: str,
        *,
        recipient_subnet_ref: str,
        recipient_key_ref: str,
        zone: str,
        redemption_id: str,
        now: str | None = None,
    ) -> dict[str, Any]:
        grant_id, token = self._parse_link(link)
        redemption_token = str(redemption_id or "").strip()
        if not redemption_token:
            raise TrialAccessError("redemption_id is required")
        current_time = self._timestamp(now or utc_now(), field="now")
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            self._finish_redemption()
            grant = self.store.get_grant(grant_id)
            credential = _read(self._credential_path(grant_id))
            if credential.get("grant_id") != grant_id:
                raise TrialAccessError("Trial access credential record is inconsistent")
            actual_hash = "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(str(credential.get("token_hash") or ""), actual_hash):
                raise TrialAccessError("Trial capability token is invalid")
            if grant.recipient_subnet_ref != recipient_subnet_ref:
                raise TrialAccessError("Trial access belongs to another subnet")
            if grant.recipient_key_ref != recipient_key_ref:
                raise TrialAccessError("Trial access belongs to another recipient key")
            if zone not in grant.allowed_zones:
                raise TrialAccessError("Trial access is not valid in this zone")
            receipt_path = self._redemption_path(redemption_token)
            if receipt_path.is_file():
                receipt = _read(receipt_path)
                expected_receipt_identity = {
                    "schema": "adaos.application.trial_access_redemption.v1",
                    "redemption_id": redemption_token,
                    "grant_id": grant_id,
                    "application_id": grant.application_id,
                    "recipient_subnet_ref": recipient_subnet_ref,
                    "recipient_key_ref": recipient_key_ref,
                    "zone": zone,
                }
                if any(
                    receipt.get(field) != value
                    for field, value in expected_receipt_identity.items()
                ):
                    raise TrialAccessError("redemption identity already names another capability use")
                return {**receipt, "idempotent_replay": True}
            if grant.status != "active":
                raise TrialAccessError(f"Trial access is {grant.status}")
            if current_time >= self._timestamp(grant.expires_at, field="expires_at"):
                expired = replace(grant, status="expired", revision=grant.revision + 1)
                self.store.save_grant(expired, expected_revision=grant.revision)
                raise TrialAccessError("Trial access has expired")
            if grant.scope == "exact_release":
                release_digest = str(grant.release_digest)
            else:
                release_digest = str(
                    (self.store.get_channels(grant.application_id).get("channels") or {}).get("prerelease") or ""
                )
                if not release_digest:
                    raise TrialAccessError("Application has no current prerelease")
            self.store.get_release(grant.application_id, release_digest)
            uses = grant.uses + 1
            updated = replace(
                grant,
                uses=uses,
                status="consumed" if uses >= grant.max_uses else "active",
                revision=grant.revision + 1,
            )
            receipt = {
                "schema": "adaos.application.trial_access_redemption.v1",
                "redemption_id": redemption_token,
                "grant_id": grant_id,
                "application_id": grant.application_id,
                "release_digest": release_digest,
                "recipient_subnet_ref": recipient_subnet_ref,
                "recipient_key_ref": recipient_key_ref,
                "zone": zone,
                "redeemed_at": current_time.isoformat(),
                "grant_revision": updated.revision,
                "idempotent_replay": False,
            }
            atomic_write_json(self._pending_redemption, {"grant": updated.to_dict(), "receipt": receipt})
            self._finish_redemption()
            return receipt

    def revoke(self, grant_id: str, *, publisher_ref: str, expected_revision: int) -> TrialAccessGrant:
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            self._finish_redemption()
            grant = self.store.get_grant(grant_id)
            if grant.publisher_ref != publisher_ref:
                raise TrialAccessError("only the Application publisher may revoke Trial access")
            if grant.revision != expected_revision:
                from .store import ApplicationRevisionConflict

                raise ApplicationRevisionConflict(expected=expected_revision, observed=grant.revision)
            if grant.status == "revoked":
                return grant
            revoked = replace(grant, status="revoked", revision=grant.revision + 1)
            return self.store.save_grant(revoked, expected_revision=grant.revision)


class ApplicationAccessService:
    """Application-scoped role and permission grants over release declarations."""

    def __init__(self, applications: ApplicationService) -> None:
        self.applications = applications
        self.store = applications.store

    @staticmethod
    def _grant_id(application_id: str, subject_ref: str, idempotency_key: str) -> str:
        identity = "\0".join(
            (
                str(application_id or "").strip(),
                str(subject_ref or "").strip(),
                str(idempotency_key or "").strip(),
            )
        )
        return "appgrant." + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _subject_kind(subject_ref: str, constraints: dict[str, Any]) -> str:
        explicit = str(constraints.get("subject_kind") or "").strip().lower()
        if explicit:
            return explicit
        token = str(subject_ref or "")
        if token.startswith("session:guest") or ":guest" in token:
            return "guest"
        if token.startswith("child:") or ":child" in token:
            return "child"
        return "user"

    def _audit(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.store.append_application_access_audit(
            {
                "occurred_at": utc_now(),
                **dict(payload),
            }
        )

    def _notify_grant_change(self, application_id: str) -> None:
        from adaos.services.application_launcher_events import publish_application_access_changed

        publish_application_access_changed(self.store.state_dir, application_id)

    def grant_access(
        self,
        application_id: str,
        *,
        release_digest: str,
        subject_ref: str,
        application_roles: tuple[str, ...],
        issuer_ref: str,
        idempotency_key: str,
        permission_ceiling: tuple[str, ...] | None = None,
        explicit_denies: tuple[str, ...] = (),
        constraints: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
    ) -> ApplicationAccessGrant:
        release = _read_access_declarations(self.store, application_id, release_digest)
        profile = release.permission_profile
        role_map = {item.role_id: item for item in release.application_roles}
        role_ids = set(role_map)
        unknown_roles = sorted(set(application_roles) - role_ids)
        if unknown_roles:
            raise ApplicationAccessError("unknown Application roles: " + ", ".join(unknown_roles))
        ceiling = tuple(profile.flat_permissions if permission_ceiling is None else permission_ceiling)
        unknown_permissions = sorted(set(ceiling) - set(profile.flat_permissions))
        if unknown_permissions:
            raise ApplicationAccessError("unknown Application permissions: " + ", ".join(unknown_permissions))
        deny_unknown = sorted(set(explicit_denies) - set(profile.flat_permissions))
        if deny_unknown:
            raise ApplicationAccessError("unknown explicit deny permissions: " + ", ".join(deny_unknown))
        constraint_payload = dict(constraints or {})
        runtime_root_ref = application_access_runtime_root(constraint_payload.get("runtime_root_ref"))
        if runtime_root_ref != "workspace":
            idempotency_key = f"{runtime_root_ref}/{idempotency_key}"
        subject_kind = self._subject_kind(subject_ref, constraint_payload)
        constraint_payload.setdefault("subject_kind", subject_kind)
        platform_role = str(
            constraint_payload.get("platform_role")
            or ("guest" if subject_kind == "guest" else "child" if subject_kind == "child" else "member")
        ).strip().lower()
        unassignable = sorted(
            role_id
            for role_id in application_roles
            if platform_role not in role_map[role_id].assignable_to
        )
        if unassignable:
            raise ApplicationAccessError(
                f"Application roles are not assignable to {platform_role}: " + ", ".join(unassignable)
            )
        high_risk = sorted(item for item in ceiling if is_high_risk_permission(item))
        if subject_kind == "guest":
            if expires_at is None:
                raise ApplicationAccessError("guest Application access requires expires_at")
            if constraint_payload.get("profile_binding") is True:
                raise ApplicationAccessError("guest Application access cannot bind a user profile")
            if constraint_payload.get("session_bound") is False:
                raise ApplicationAccessError("guest Application access must be session-bound")
            if constraint_payload.get("durable_approvals") is True:
                raise ApplicationAccessError("guest Application access cannot create durable approvals")
            constraint_payload["profile_binding"] = False
            constraint_payload["session_bound"] = True
            constraint_payload["durable_approvals"] = False
            if subject_ref.startswith("session:"):
                constraint_payload.setdefault("session_ref", subject_ref)
            if high_risk and not constraint_payload.get("guest_sensitive_override"):
                raise ApplicationAccessError("guest Application access cannot include sensitive permissions by default")
        child_external_data = bool(
            profile.privacy_labels.get("sent_off_device")
            or profile.privacy_labels.get("tracking")
        )
        if (
            subject_kind == "child"
            and (high_risk or child_external_data)
            and not constraint_payload.get("guardian_approval_id")
        ):
            raise ApplicationAccessError("child sensitive Application access requires guardian approval")
        grant = ApplicationAccessGrant(
            grant_id=self._grant_id(application_id, subject_ref, idempotency_key),
            subject_ref=subject_ref,
            application_id=application_id,
            application_roles=application_roles,
            permission_ceiling=ceiling,
            explicit_denies=explicit_denies,
            constraints=constraint_payload,
            issuer_ref=issuer_ref,
            reviewed_permission_profile_digest=profile.digest,
            expires_at=expires_at,
            revision=1,
        )
        try:
            existing = self.store.get_application_access_grant(grant.grant_id)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            expected = replace(grant, created_at=existing.created_at, updated_at=existing.updated_at, revision=existing.revision)
            if existing != expected:
                raise ApplicationAccessError("idempotency key already names different Application access")
            return existing
        saved = self.store.save_application_access_grant(grant, expected_revision=0)
        self._audit(
            {
                "action": "grant_create",
                "application_id": saved.application_id,
                "subject_ref": saved.subject_ref,
                "grant_id": saved.grant_id,
                "issuer_ref": issuer_ref,
                "application_roles": list(saved.application_roles),
                "permission_ceiling": list(saved.permission_ceiling),
                "explicit_denies": list(saved.explicit_denies),
                "constraints": dict(saved.constraints),
                "expires_at": saved.expires_at,
                "status": saved.status,
                "reviewed_permission_profile_digest": saved.reviewed_permission_profile_digest,
                "subject_kind": subject_kind,
            }
        )
        if subject_kind == "guest":
            self._audit(
                {
                    "action": "guest_access",
                    "application_id": saved.application_id,
                    "subject_ref": saved.subject_ref,
                    "grant_id": saved.grant_id,
                    "expires_at": saved.expires_at,
                    "session_bound": True,
                    "profile_binding": False,
                    "reviewed_permission_profile_digest": saved.reviewed_permission_profile_digest,
                }
            )
        if subject_kind == "child" and constraint_payload.get("guardian_approval_id"):
            self._audit(
                {
                    "action": "guardian_approval",
                    "application_id": saved.application_id,
                    "subject_ref": saved.subject_ref,
                    "grant_id": saved.grant_id,
                    "approval_id": constraint_payload["guardian_approval_id"],
                    "reviewed_permission_profile_digest": saved.reviewed_permission_profile_digest,
                }
            )
        self._notify_grant_change(saved.application_id)
        return saved

    def change_access(
        self,
        grant_id: str,
        *,
        release_digest: str,
        application_roles: tuple[str, ...],
        issuer_ref: str,
        expected_revision: int,
        permission_ceiling: tuple[str, ...] | None = None,
        explicit_denies: tuple[str, ...] | None = None,
        constraints: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
    ) -> ApplicationAccessGrant:
        current = self.store.get_application_access_grant(grant_id)
        if current.revision != expected_revision:
            from .store import ApplicationRevisionConflict

            raise ApplicationRevisionConflict(expected=expected_revision, observed=current.revision)
        release = _read_access_declarations(self.store, current.application_id, release_digest)
        profile = release.permission_profile
        role_map = {item.role_id: item for item in release.application_roles}
        unknown_roles = sorted(set(application_roles) - set(role_map))
        if unknown_roles:
            raise ApplicationAccessError("unknown Application roles: " + ", ".join(unknown_roles))
        ceiling = tuple(permission_ceiling if permission_ceiling is not None else current.permission_ceiling)
        denies = tuple(explicit_denies if explicit_denies is not None else current.explicit_denies)
        unknown_permissions = sorted((set(ceiling) | set(denies)) - set(profile.flat_permissions))
        if unknown_permissions:
            raise ApplicationAccessError("unknown Application permissions: " + ", ".join(unknown_permissions))
        next_constraints = dict(current.constraints if constraints is None else constraints)
        if "runtime_root_ref" in current.constraints:
            next_constraints.setdefault("runtime_root_ref", current.runtime_root_ref)
        if application_access_runtime_root(next_constraints.get("runtime_root_ref")) != current.runtime_root_ref:
            raise ApplicationAccessError("Application grant runtime scope cannot change")
        if next_constraints.get("intent_digest") != current.constraints.get("intent_digest"):
            raise ApplicationAccessError("Application grant intent scope cannot change")
        if next_constraints.get("consent_source_grant") != current.constraints.get("consent_source_grant"):
            raise ApplicationAccessError("Application grant consent source cannot change")
        subject_kind = self._subject_kind(current.subject_ref, next_constraints)
        next_constraints.setdefault("subject_kind", subject_kind)
        platform_role = str(
            next_constraints.get("platform_role")
            or ("guest" if subject_kind == "guest" else "child" if subject_kind == "child" else "member")
        ).strip().lower()
        unassignable = sorted(
            role_id for role_id in application_roles if platform_role not in role_map[role_id].assignable_to
        )
        if unassignable:
            raise ApplicationAccessError(
                f"Application roles are not assignable to {platform_role}: " + ", ".join(unassignable)
            )
        high_risk = sorted(item for item in ceiling if is_high_risk_permission(item))
        next_expiry = expires_at if expires_at is not None else current.expires_at
        if subject_kind == "guest":
            if next_expiry is None:
                raise ApplicationAccessError("guest Application access requires expires_at")
            if next_constraints.get("profile_binding") is True:
                raise ApplicationAccessError("guest Application access cannot bind a user profile")
            if next_constraints.get("session_bound") is False:
                raise ApplicationAccessError("guest Application access must be session-bound")
            if next_constraints.get("durable_approvals") is True:
                raise ApplicationAccessError("guest Application access cannot create durable approvals")
            next_constraints["profile_binding"] = False
            next_constraints["session_bound"] = True
            next_constraints["durable_approvals"] = False
            if current.subject_ref.startswith("session:"):
                next_constraints.setdefault("session_ref", current.subject_ref)
            if high_risk and not next_constraints.get("guest_sensitive_override"):
                raise ApplicationAccessError("guest Application access cannot include sensitive permissions by default")
        if subject_kind == "child" and (
            high_risk
            or profile.privacy_labels.get("sent_off_device")
            or profile.privacy_labels.get("tracking")
            or any(role_map[role_id].sensitive for role_id in application_roles)
        ) and not next_constraints.get("guardian_approval_id"):
            raise ApplicationAccessError("child sensitive Application access requires guardian approval")
        changed = replace(
            current,
            application_roles=application_roles,
            permission_ceiling=ceiling,
            explicit_denies=denies,
            constraints=next_constraints,
            issuer_ref=issuer_ref,
            reviewed_permission_profile_digest=profile.digest,
            expires_at=next_expiry,
            status="active",
            revision=current.revision + 1,
            updated_at=utc_now(),
        )
        saved = self.store.save_application_access_grant(changed, expected_revision=current.revision)
        self._audit(
            {
                "action": "role_change",
                "application_id": saved.application_id,
                "subject_ref": saved.subject_ref,
                "grant_id": saved.grant_id,
                "issuer_ref": issuer_ref,
                "previous_application_roles": list(current.application_roles),
                "application_roles": list(saved.application_roles),
                "permission_ceiling": list(saved.permission_ceiling),
                "explicit_denies": list(saved.explicit_denies),
                "constraints": dict(saved.constraints),
                "expires_at": saved.expires_at,
                "reviewed_permission_profile_digest": saved.reviewed_permission_profile_digest,
            }
        )
        self._notify_grant_change(saved.application_id)
        return saved

    def revoke_access(
        self,
        grant_id: str,
        *,
        issuer_ref: str,
        expected_revision: int,
    ) -> ApplicationAccessGrant:
        grant = self.store.get_application_access_grant(grant_id)
        if grant.status == "revoked":
            return grant
        if grant.revision != expected_revision:
            from .store import ApplicationRevisionConflict

            raise ApplicationRevisionConflict(expected=expected_revision, observed=grant.revision)
        revoked = replace(grant, status="revoked", revision=grant.revision + 1, updated_at=utc_now())
        saved = self.store.save_application_access_grant(revoked, expected_revision=grant.revision)
        self._audit(
            {
                "action": "grant_revoke",
                "application_id": saved.application_id,
                "subject_ref": saved.subject_ref,
                "grant_id": saved.grant_id,
                "issuer_ref": issuer_ref,
                "application_roles": list(saved.application_roles),
                "permission_ceiling": list(saved.permission_ceiling),
                "explicit_denies": list(saved.explicit_denies),
                "constraints": dict(saved.constraints),
                "expires_at": saved.expires_at,
                "status": saved.status,
                "reviewed_permission_profile_digest": saved.reviewed_permission_profile_digest,
            }
        )
        self._notify_grant_change(saved.application_id)
        return saved

    def decide(
        self,
        application_id: str,
        *,
        release_digest: str,
        subject_ref: str,
        permission_id: str,
        app_capability: str,
        actor_chain: Mapping[str, Any],
        component_capabilities: tuple[str, ...] = (),
        approval_id: str | None = None,
        observation: Mapping[str, Any] | None = None,
        defer_audit: bool = False,
        fresh_inputs: bool = False,
    ) -> ApplicationAccessDecision:
        return self.decide_observed(
            application_id, release_digest=release_digest, subject_ref=subject_ref,
            permission_id=permission_id, app_capability=app_capability,
            actor_chain=actor_chain, component_capabilities=component_capabilities,
            approval_id=approval_id, observation=observation, defer_audit=defer_audit,
            fresh_inputs=fresh_inputs, capture_grant_set=False,
        ).decision

    def decide_observed(
        self,
        application_id: str,
        *,
        release_digest: str,
        subject_ref: str,
        permission_id: str,
        app_capability: str,
        actor_chain: Mapping[str, Any],
        component_capabilities: tuple[str, ...] = (),
        approval_id: str | None = None,
        observation: Mapping[str, Any] | None = None,
        defer_audit: bool = False,
        fresh_inputs: bool = True,
        capture_grant_set: bool = True,
        require_resource_scope: bool = False,
        offer_resource_consent: bool = False,
    ) -> ApplicationAccessDecisionReceipt:
        if fresh_inputs:
            # Explicit launch admission verifies the current owner records,
            # not a time-windowed allow or a collection-marker cache hit.
            release = _read_access_declarations(self.store, application_id, release_digest)
            subject_grants = tuple(self.store.list_application_access_grants(
                application_id, subject_ref=subject_ref, require_addressed=True,
            ))
        else:
            release, subject_grants = _decision_inputs(
                self.store,
                application_id,
                release_digest,
                subject_ref,
            )
        chain = {
            **dict(actor_chain or {}),
            "application_id": application_id,
            "subject_ref": subject_ref,
        }
        runtime_root_ref = application_access_runtime_root(chain.get("runtime_root_ref"))
        subject_grants = application_grants_for_context(
            subject_grants, runtime_root_ref=runtime_root_ref, intent_digest=chain.get("intent_digest"),
        )
        candidates = subject_grants
        resource = chain.get("resource_ref")
        if require_resource_scope:
            addressed = tuple(item for item in candidates if resource in item.partition_scope)
            unscoped = tuple(item for item in candidates if not item.partition_scope)
            candidates = addressed or unscoped or (
                () if offer_resource_consent and not release.application_roles else candidates
            )
        else:
            applicable = tuple(item for item in candidates if not item.resource_scope or chain.get("resource_ref") in item.resource_scope)
            candidates = applicable or candidates
        profile_digest = release.permission_profile.digest
        matching = tuple(item for item in candidates if item.reviewed_permission_profile_digest == profile_digest)
        grant = (matching or candidates or (None,))[0]
        if require_resource_scope:
            now = datetime.now(timezone.utc)
            denial = next((
                item for item in subject_grants if item.reviewed_permission_profile_digest == profile_digest
                and item.status == "active" and permission_id in item.explicit_denies
                and (item.expires_at is None or datetime.fromisoformat(item.expires_at.replace("Z", "+00:00")) > now)
                and (not item.partition_scope or resource in item.partition_scope)
                and (not item.resource_scope or resource in item.resource_scope)
                and item.constraints.get("webspace_id", chain.get("webspace_id")) == chain.get("webspace_id")
            ), None)
            intent_grant = next((item for item in matching if item.constraints.get("intent_digest")), None)
            ask_policy = next((
                item for item in subject_grants if item.reviewed_permission_profile_digest == profile_digest
                and item.status == "active" and permission_id in item.constraints.get("ask_each_time", ())
                and resource_consent_can_narrow_grant(item, None)
            ), None)
            grant = denial or intent_grant or ask_policy or grant
        if offer_resource_consent and grant is not None:
            offer_resource_consent = resource_consent_can_narrow_grant(grant, resource)
        if offer_resource_consent and release.application_roles:
            offer_resource_consent = bool(grant is not None and resource_consent_roles(
                release.permission_profile, release.application_roles, grant,
                permission_id=permission_id, app_capability=app_capability,
            ))
        decision = evaluate_application_access(
            profile=release.permission_profile,
            roles=release.application_roles,
            grant=grant,
            permission_id=permission_id,
            app_capability=app_capability,
            actor_chain=chain,
            component_capabilities=component_capabilities,
            approval_id=approval_id,
            require_resource_scope=require_resource_scope,
            offer_resource_consent=offer_resource_consent,
        )
        audit_payload = {
            "action": "permission_decision",
            "application_id": application_id,
            "subject_ref": subject_ref,
            "grant_id": decision.grant_id,
            "decision": decision.decision,
            "reason_code": decision.reason_code,
            "permission_id": decision.permission_id,
            "app_capability": decision.app_capability,
            "approval_id": decision.approval_id,
            "reviewed_permission_profile_digest": profile_digest,
            "actor_chain": dict(decision.actor_chain),
        }
        if observation is not None:
            audit_payload.update(
                {
                    "runtime_observation": True,
                    "network_destination": str(
                        observation.get("network_destination") or ""
                    ).strip(),
                    "data_categories": sorted(
                        {
                            str(item).strip()
                            for item in observation.get("data_categories") or ()
                            if str(item).strip()
                        }
                    ),
                }
            )
        if defer_audit:
            _defer_application_access_audit(self.store, audit_payload)
        else:
            self._audit(audit_payload)
        return ApplicationAccessDecisionReceipt(
            decision=decision, grant=grant,
            grant_set_digest=application_grant_set_digest(subject_grants) if capture_grant_set else None,
            offer_resource_consent=offer_resource_consent,
        )


__all__ = [
    "ApplicationAccessError",
    "ApplicationAccessService",
    "prewarm_application_access_inputs",
    "TrialAccessError",
    "TrialAccessService",
]
