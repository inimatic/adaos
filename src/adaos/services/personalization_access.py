from __future__ import annotations

import contextlib
import copy
import json
import os
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping
from uuid import uuid4

from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.policy.live_input_diagnostics import LivePolicyInput, record_live_policy_input_commits

from adaos.domain.personalization_access import (
    AuditRecord,
    DATA_ZONE_RULES,
    DesktopInviteRole,
    DeviceKey,
    Grant,
    GrantConstraint,
    Invite,
    Membership,
    PolicyDecision,
    Preference,
    RecoveryAction,
    ROLE_PRESET_CAPABILITIES,
    ScopeRef,
    SessionKey,
    SubjectRef,
    UserKey,
    UserProfile,
    validate_capability,
)


class PersonalizationAccessError(RuntimeError):
    """Raised when the Phase 1 access kernel rejects a state transition."""


_AUDIT_DIAGNOSTICS_LOCK = threading.Lock()
_ACCESS_TRANSACTIONS = threading.local()
_ACCESS_READ_TRANSACTIONS = threading.local()
_LIVE_POLICY_INPUTS: dict[str, LivePolicyInput] = {"memberships": "membership", "sessions": "session"}
_AUDIT_DIAGNOSTICS: dict[str, Any] = {
    "schema": "adaos.personalization.audit_diagnostics.v1",
    "successful_read_suppressed_total": 0,
    "last_successful_read_suppressed_at": None,
    "last_successful_read_action": None,
}


def _record_successful_read_audit_suppressed(action: str) -> None:
    with _AUDIT_DIAGNOSTICS_LOCK:
        _AUDIT_DIAGNOSTICS["successful_read_suppressed_total"] = (
            int(_AUDIT_DIAGNOSTICS.get("successful_read_suppressed_total") or 0) + 1
        )
        _AUDIT_DIAGNOSTICS["last_successful_read_suppressed_at"] = time.time()
        _AUDIT_DIAGNOSTICS["last_successful_read_action"] = str(action or "").strip() or None


def personalization_access_diagnostics() -> dict[str, Any]:
    with _AUDIT_DIAGNOSTICS_LOCK:
        return dict(_AUDIT_DIAGNOSTICS)


def _now_ts() -> float:
    return float(time.time())


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _ref_key(ref: SubjectRef | ScopeRef | Mapping[str, Any] | None) -> str:
    if ref is None:
        return ""
    if isinstance(ref, (SubjectRef, ScopeRef)):
        return ref.ref()
    data = _dict(ref)
    kind = str(data.get("kind") or "").strip()
    ref_id = str(data.get("id") or "").strip()
    return f"{kind}:{ref_id}" if kind and ref_id else ""


def _subject_from_dict(value: Mapping[str, Any]) -> SubjectRef:
    return SubjectRef(str(value.get("kind") or ""), str(value.get("id") or ""))


def _scope_from_dict(value: Mapping[str, Any]) -> ScopeRef:
    return ScopeRef(str(value.get("kind") or ""), str(value.get("id") or ""))


def _scopes_from_list(value: Any) -> tuple[ScopeRef, ...]:
    scopes: list[ScopeRef] = []
    for item in _list(value):
        data = _dict(item)
        if not data:
            continue
        scopes.append(_scope_from_dict(data))
    return tuple(scopes)


def _grant_constraint_from_dict(value: Mapping[str, Any] | None, *, fallback_expires_at: Any = None) -> GrantConstraint:
    data = _dict(value)
    expires_at = data.get("expires_at", fallback_expires_at)
    return GrantConstraint(
        expires_at=float(expires_at) if expires_at is not None else None,
        requires_approval_for=tuple(str(item) for item in _list(data.get("requires_approval_for"))),
        child_mode=bool(data.get("child_mode", False)),
        allowed_scopes=_scopes_from_list(data.get("allowed_scopes")),
        allowed_skill_classes=tuple(str(item) for item in _list(data.get("allowed_skill_classes"))),
        allowed_tool_classes=tuple(str(item) for item in _list(data.get("allowed_tool_classes"))),
        delegation=tuple(str(item) for item in _list(data.get("delegation"))),
    )


def _scope_matches(grant_scope: Mapping[str, Any] | None, requested_scope: ScopeRef | None) -> bool:
    if requested_scope is None:
        return True
    if not isinstance(grant_scope, Mapping):
        return False
    if _ref_key(grant_scope) == requested_scope.ref():
        return True
    # A subnet-level grant is intentionally broad for Phase 1.
    return str(grant_scope.get("kind") or "") == "subnet"


def _not_expired(record: Mapping[str, Any], *, now: float) -> bool:
    expires_at = record.get("expires_at")
    if expires_at is None:
        constraints = _dict(record.get("constraints"))
        expires_at = constraints.get("expires_at")
    if expires_at is None:
        return True
    try:
        return float(expires_at) > now
    except Exception:
        return False


def _record_status(record: Mapping[str, Any]) -> str:
    return str(record.get("status") or "active").strip() or "active"


def _data_zone_rules(zone: str) -> dict[str, Any]:
    return dict(DATA_ZONE_RULES.get(zone) or {})


def _access_transaction(method):
    """Keep store operations and policy decisions on one locked facts snapshot."""
    @wraps(method)
    def operation(self, *args, **kwargs):
        with self.batch():
            return copy.deepcopy(method(self, *args, **kwargs))
    return operation


def _access_read_transaction(method):
    """Read a committed facts generation; never join an unrelated writer."""
    @wraps(method)
    def operation(self, *args, **kwargs):
        with self.read_batch():
            return copy.deepcopy(method(self, *args, **kwargs))
    return operation


class PersonalizationAccessStore:
    """Small JSON-backed Phase 1 store for identity/access facts.

    The store persists JSON-able contract dictionaries. Runtime services can
    later replace this backend without changing the policy kernel contract.
    """

    _BUCKETS = (
        "users",
        "profiles",
        "preferences",
        "user_keys",
        "device_keys",
        "sessions",
        "memberships",
        "grants",
        "desktop_policies",
        "invites",
        "recovery_actions",
        "revocations",
        "audit",
    )
    _MAX_AUDIT_RECORDS = 2000

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).resolve() if path else None
        self._transaction_key = str(self.path) if self.path else id(self)
        self._memory_lock = threading.RLock()
        self._write_data: dict[str, Any] = self._empty_facts()
        self._loaded_signature: tuple[int, ...] | None = None
        self._committed_cache: tuple[tuple[int, ...], dict[str, Any]] | None = None
        self._committed_desktop_access: tuple[
            dict[str, Any], dict[str, dict[str, list[tuple[int, Mapping[str, Any]]]]],
        ] | None = None
        self._batch_depth = 0
        self._batch_dirty = False
        self._batch_failed = False
        self._batch_policy_before: dict[tuple[str, str], Any] = {}
        with self.read_batch():
            pass

    @classmethod
    def _empty_facts(cls) -> dict[str, Any]:
        return {key: ({} if key != "audit" else []) for key in cls._BUCKETS}

    @property
    def _data(self) -> dict[str, Any]:
        readers = getattr(_ACCESS_READ_TRANSACTIONS, "active", {})
        # Writer data and committed reader data never alias. A reader can see
        # the old committed generation while a writer stages the next one.
        return readers.get(self._transaction_key, self._write_data)

    @_data.setter
    def _data(self, payload: dict[str, Any]) -> None:
        self._write_data = payload

    @staticmethod
    def _signature(stat: os.stat_result) -> tuple[int, ...]:
        # Atomic replacement changes the file identity even if the byte count
        # and modification timestamp happen to match the previous generation.
        return (int(stat.st_dev), int(stat.st_ino), int(stat.st_ctime_ns),
                int(stat.st_mtime_ns), int(stat.st_size))

    def _validate_facts(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or any(
            key in payload and not isinstance(payload[key], list if key == "audit" else dict)
            for key in self._BUCKETS
        ):
            raise PersonalizationAccessError("access facts have an invalid bucket shape")
        return {key: _list(payload.get(key)) if key == "audit" else _dict(payload.get(key))
                for key in self._BUCKETS}

    def _committed_facts(self) -> tuple[tuple[int, ...] | None, dict[str, Any]]:
        """Observe one atomically published file without a mutation lock.

        Cached *facts*, not authorization decisions: every outer read checks
        the file generation. No TTL and no stale-on-error behavior. Parse
        outside a shared lock so revocation/admission do not queue behind a
        writer's JSON/audit serialization or a different reader's disk I/O.
        """
        assert self.path is not None
        observed_file = False
        for _ in range(3):
            try:
                signature = self._signature(self.path.stat())
                observed_file = True
                cached = self._committed_cache
                if cached is not None and cached[0] == signature:
                    return cached
                # The writer publishes with atomic replace. Validate that the
                # observed generation did not change while reading/parsing.
                raw = self.path.read_bytes()
                if self._signature(self.path.stat()) != signature:
                    continue
                payload = self._validate_facts(json.loads(raw))
                result = (signature, payload)
                self._committed_cache = result
                return result
            except FileNotFoundError as exc:
                if observed_file or self._committed_cache is not None or self._loaded_signature is not None:
                    raise PersonalizationAccessError("committed access facts disappeared") from exc
                # Only a never-initialized store may start with empty facts.
                if not self.path.exists():
                    return None, self._empty_facts()
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise PersonalizationAccessError("access facts cannot be read; refusing an empty-state fallback") from exc
        raise PersonalizationAccessError("access facts changed during observation")

    def _load(self) -> None:
        if self.path is None:
            return
        signature, committed = self._committed_facts()
        if signature is not None and signature == self._loaded_signature:
            return
        # The mutation transaction has its own copy. Never mutate a cached
        # committed generation being used by admitted realtime readers.
        self._data = copy.deepcopy(committed)
        self._loaded_signature = signature

    def save(self) -> None:
        with self.batch():
            self._batch_dirty = True

    def _track_policy_input(self, bucket: str, key: str) -> None:
        owner = _ACCESS_TRANSACTIONS.active[self._transaction_key]
        owner._batch_policy_before.setdefault((bucket, key), self._data[bucket].get(key))

    def _save_now(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        temporary_path.write_text(
            # Machine-owned facts are not a pretty-printed document. Compact
            # encoding uses the native JSON encoder, avoiding a Python/GIL walk
            # of the entire bounded audit tail on each authorized SDK entry.
            # Keep the same locked snapshot, audit records and atomic replace.
            json.dumps(self._data, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        deadline = time.time() + 1.0
        try:
            while True:
                try:
                    temporary_path.replace(self.path)
                    stat = self.path.stat()
                    self._loaded_signature = self._signature(stat)
                    return
                except PermissionError:
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.01)
        finally:
            with contextlib.suppress(OSError):
                temporary_path.unlink()

    @contextmanager
    def read_batch(self) -> Iterator[None]:
        key = self._transaction_key
        if key in getattr(_ACCESS_TRANSACTIONS, "active", {}):
            # Reads within an explicit mutation transaction see its staged
            # facts, using the existing writer's lock and rollback semantics.
            with self.batch():
                yield
            return
        active = getattr(_ACCESS_READ_TRANSACTIONS, "active", None)
        if active is None:
            active = _ACCESS_READ_TRANSACTIONS.active = {}
        if key in active:
            yield
            return
        if self.path is None:
            with self._memory_lock:
                snapshot = copy.deepcopy(self._write_data)
        else:
            _, snapshot = self._committed_facts()
        active[key] = snapshot
        try:
            yield
        finally:
            active.pop(key, None)

    @contextmanager
    def batch(self) -> Iterator[None]:
        active = getattr(_ACCESS_TRANSACTIONS, "active", None)
        if active is None:
            active = _ACCESS_TRANSACTIONS.active = {}
        key = self._transaction_key
        if key in getattr(_ACCESS_READ_TRANSACTIONS, "active", {}):
            raise PersonalizationAccessError("cannot mutate a committed read snapshot")
        # An active transaction on this thread already holds the path's lock.
        # Re-resolving the path and creating its directory on each nested
        # policy read turns a desktop catalog into hundreds of filesystem ops.
        lock = contextlib.nullcontext() if key in active else (
            mutation_lock(self.path.with_suffix(self.path.suffix + ".lock")) if self.path else self._memory_lock
        )
        with lock:
            owner = active.get(key)
            if owner is not None and owner is not self:
                # Factories may create another facade inside the same transaction.
                # Join its live snapshot instead of reloading and committing stale facts.
                self._data = owner._data
                self._batch_depth += 1
                try:
                    yield
                except BaseException:
                    owner._batch_failed = True
                    raise
                finally:
                    owner._batch_dirty |= self._batch_dirty
                    self._batch_dirty = False
                    # This facade borrowed mutable staging data. Never reuse
                    # that alias after the outer owner commits or aborts.
                    self._loaded_signature = None
                    self._batch_depth -= 1
                return
            outer = self._batch_depth == 0
            if outer:
                previous = self._data if self.path else copy.deepcopy(self._data)
                self._load()
                self._batch_dirty = self._batch_failed = False
                active[key] = self
            self._batch_depth += 1
            try:
                yield
                if outer:
                    if self._batch_failed:
                        raise PersonalizationAccessError("access transaction was aborted by a nested operation")
                    if self._batch_dirty:
                        self._save_now()
                        changed = {
                            _LIVE_POLICY_INPUTS[bucket]
                            for (bucket, key), previous_value in self._batch_policy_before.items()
                            if self._data[bucket].get(key) != previous_value
                        }
                        if changed:
                            record_live_policy_input_commits(*changed)
            except BaseException:
                self._batch_failed = True
                if outer:
                    self._data = previous
                    # A failed persisted transaction may have mutated the
                    # in-memory object before save/rollback. Force the next
                    # read to re-establish the file as the authority.
                    if self.path is not None:
                        self._loaded_signature = None
                raise
            finally:
                self._batch_depth -= 1
                if outer:
                    self._batch_dirty = self._batch_failed = False
                    self._batch_policy_before.clear()
                    active.pop(key, None)

    @_access_read_transaction
    def snapshot(self, *, buckets: Iterable[str] | None = None) -> dict[str, Any]:
        if buckets is None:
            return self._data
        return {key: self._data[key] for key in buckets}

    @_access_transaction
    def put_user(self, subject: SubjectRef, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if subject.kind != "user":
            raise PersonalizationAccessError(f"user subject expected: {subject.ref()}")
        data = {
            "user_id": subject.id,
            "subject": subject.to_dict(),
            "metadata": dict(metadata or {}),
        }
        self._data["users"][subject.id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_user(self, user_id: str) -> dict[str, Any] | None:
        data = self._data["users"].get(str(user_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_read_transaction
    def get_desktop_policy(self, subject: SubjectRef) -> dict[str, Any] | None:
        data = self._data["desktop_policies"].get(subject.ref())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def put_desktop_policy(self, subject: SubjectRef, allowed_desktops: list[str] | None) -> dict[str, Any]:
        data = {"subject": subject.to_dict(), "allowed_desktops": allowed_desktops, "updated_at": _now_ts()}
        self._data["desktop_policies"][subject.ref()] = data
        self.save()
        return dict(data)

    @_access_transaction
    def put_profile(self, profile: UserProfile) -> dict[str, Any]:
        data = profile.to_dict()
        self._data["profiles"][profile.user_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_profile(self, user_id: str) -> dict[str, Any] | None:
        data = self._data["profiles"].get(str(user_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def delete_user_account(self, user_id: str) -> dict[str, Any]:
        """Remove one non-owner identity and every local access credential it owns."""

        identifier = str(user_id or "").strip()
        if not identifier:
            raise PersonalizationAccessError("user_id is required")
        subject_ref = f"user:{identifier}"
        removed_device_ids = {
            key
            for key, value in self._data["device_keys"].items()
            if isinstance(value, Mapping) and str(value.get("user_id") or "").strip() == identifier
        }
        removed: dict[str, int] = {}

        def remove_matching(bucket: str, predicate) -> None:
            values = self._data[bucket]
            keys = [key for key, value in values.items() if predicate(value)]
            for key in keys:
                if bucket in _LIVE_POLICY_INPUTS:
                    self._track_policy_input(bucket, key)
                values.pop(key, None)
            removed[bucket] = len(keys)

        removed["users"] = int(self._data["users"].pop(identifier, None) is not None)
        removed["profiles"] = int(self._data["profiles"].pop(identifier, None) is not None)
        remove_matching(
            "preferences",
            lambda value: isinstance(value, Mapping) and _ref_key(value.get("subject")) == subject_ref,
        )
        remove_matching(
            "user_keys",
            lambda value: isinstance(value, Mapping) and str(value.get("user_id") or "").strip() == identifier,
        )
        remove_matching(
            "device_keys",
            lambda value: isinstance(value, Mapping) and str(value.get("user_id") or "").strip() == identifier,
        )
        remove_matching(
            "sessions",
            lambda value: isinstance(value, Mapping)
            and (
                _ref_key(value.get("subject")) == subject_ref
                or str(value.get("device_id") or "").strip() in removed_device_ids
            ),
        )
        for bucket in ("memberships", "grants"):
            remove_matching(
                bucket,
                lambda value: isinstance(value, Mapping) and _ref_key(value.get("subject")) == subject_ref,
            )
        self.save()
        return {"user_id": identifier, "removed": removed}

    @_access_transaction
    def put_preference(self, preference: Preference) -> dict[str, Any]:
        data = preference.to_dict()
        key = self._preference_key(preference.subject, preference.key, preference.scope)
        self._data["preferences"][key] = data
        self.save()
        return data

    @_access_read_transaction
    def get_preference(
        self,
        subject: SubjectRef,
        key: str,
        scope: ScopeRef | None = None,
    ) -> dict[str, Any] | None:
        data = self._data["preferences"].get(self._preference_key(subject, key, scope))
        return dict(data) if isinstance(data, Mapping) else None

    @_access_read_transaction
    def list_preferences(self, subject: SubjectRef, scope: ScopeRef | None = None) -> list[dict[str, Any]]:
        scope_key = scope.ref() if scope else ""
        result: list[dict[str, Any]] = []
        for raw in self._data["preferences"].values():
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            if _ref_key(item.get("subject")) != subject.ref():
                continue
            if scope is not None and _ref_key(item.get("scope")) != scope_key:
                continue
            result.append(item)
        result.sort(key=lambda item: str(item.get("key") or ""))
        return result

    def _preference_key(self, subject: SubjectRef, key: str, scope: ScopeRef | None = None) -> str:
        return "\0".join([subject.ref(), scope.ref() if scope else "", str(key or "").strip()])

    @_access_transaction
    def put_user_key(self, key: UserKey) -> dict[str, Any]:
        data = key.to_dict()
        self._data["user_keys"][key.key_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_user_key(self, key_id: str) -> dict[str, Any] | None:
        data = self._data["user_keys"].get(str(key_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_user_key(self, key_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_user_key(key_id)
        if data is None:
            raise PersonalizationAccessError(f"user key not found: {key_id}")
        data.update(dict(patch))
        self._data["user_keys"][key_id] = data
        self.save()
        return data

    @_access_transaction
    def put_device_key(self, key: DeviceKey) -> dict[str, Any]:
        data = key.to_dict()
        self._data["device_keys"][key.device_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_device_key(self, device_id: str) -> dict[str, Any] | None:
        data = self._data["device_keys"].get(str(device_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_device_key(self, device_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_device_key(device_id)
        if data is None:
            raise PersonalizationAccessError(f"device key not found: {device_id}")
        data.update(dict(patch))
        self._data["device_keys"][device_id] = data
        self.save()
        return data

    @_access_transaction
    def put_session(self, session: SessionKey) -> dict[str, Any]:
        data = session.to_dict()
        self._track_policy_input("sessions", session.session_id)
        self._data["sessions"][session.session_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_session(self, session_id: str) -> dict[str, Any] | None:
        data = self._data["sessions"].get(str(session_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_session(self, session_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_session(session_id)
        if data is None:
            raise PersonalizationAccessError(f"session not found: {session_id}")
        data.update(dict(patch))
        self._track_policy_input("sessions", session_id)
        self._data["sessions"][session_id] = data
        self.save()
        return data

    @_access_transaction
    def put_membership(self, membership: Membership) -> dict[str, Any]:
        data = membership.to_dict()
        key = membership.grant_id or f"{membership.subject.ref()}@{membership.scope.ref()}"
        self._track_policy_input("memberships", key)
        self._data["memberships"][key] = data
        self.save()
        return data

    @_access_transaction
    def put_grant(self, grant: Grant) -> dict[str, Any]:
        data = grant.to_dict()
        self._data["grants"][grant.grant_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        data = self._data["grants"].get(str(grant_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_grant(self, grant_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_grant(grant_id)
        if data is None:
            raise PersonalizationAccessError(f"grant not found: {grant_id}")
        data.update(dict(patch))
        self._data["grants"][grant_id] = data
        self.save()
        return data

    @_access_transaction
    def put_invite(self, invite: Invite) -> dict[str, Any]:
        existing = _dict(self._data["invites"].get(invite.invite_id))
        if existing and _record_status(existing) in {"accepted", "expired", "revoked"}:
            raise PersonalizationAccessError(f"invite is not mutable: {invite.invite_id}")
        data = invite.to_dict()
        self._data["invites"][invite.invite_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_invite(self, invite_id: str) -> dict[str, Any] | None:
        data = self._data["invites"].get(str(invite_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_invite(self, invite_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_invite(invite_id)
        if data is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        data.update(dict(patch))
        self._data["invites"][invite_id] = data
        self.save()
        return data

    @_access_transaction
    def put_recovery_action(self, action: RecoveryAction) -> dict[str, Any]:
        existing = _dict(self._data["recovery_actions"].get(action.recovery_id))
        if existing and _record_status(existing) in {"accepted", "expired", "revoked"}:
            raise PersonalizationAccessError(f"recovery action is not mutable: {action.recovery_id}")
        data = action.to_dict()
        self._data["recovery_actions"][action.recovery_id] = data
        self.save()
        return data

    @_access_read_transaction
    def get_recovery_action(self, recovery_id: str) -> dict[str, Any] | None:
        data = self._data["recovery_actions"].get(str(recovery_id or "").strip())
        return dict(data) if isinstance(data, Mapping) else None

    @_access_transaction
    def update_recovery_action(self, recovery_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        data = self.get_recovery_action(recovery_id)
        if data is None:
            raise PersonalizationAccessError(f"recovery action not found: {recovery_id}")
        data.update(dict(patch))
        self._data["recovery_actions"][recovery_id] = data
        self.save()
        return data

    @_access_transaction
    def append_audit(self, record: AuditRecord) -> dict[str, Any]:
        data = record.to_dict()
        audit = self._data["audit"]
        audit.append(data)
        if len(audit) > self._MAX_AUDIT_RECORDS:
            del audit[:-self._MAX_AUDIT_RECORDS]
        self.save()
        return data

    @_access_transaction
    def append_revocation(self, record: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(record)
        data.setdefault("ts", _now_ts())
        self._data["revocations"][str(data.get("revocation_id") or f"revocation-{uuid4().hex}")] = data
        self.save()
        return data

    @_access_read_transaction
    def iter_sessions(self, *, status: str = "active") -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self._data["sessions"].values()
            if isinstance(item, Mapping) and _record_status(item) == status
        ]

    @_access_read_transaction
    def iter_invites(self, *, status: str | None = "pending") -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self._data["invites"].values()
            if isinstance(item, Mapping) and (status is None or _record_status(item) == status)
        ]

    @_access_read_transaction
    def iter_grants(self, *, status: str = "active") -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self._data["grants"].values()
            if isinstance(item, Mapping) and _record_status(item) == status
        ]

    @_access_read_transaction
    def iter_memberships(self, *, status: str = "active") -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self._data["memberships"].values()
            if isinstance(item, Mapping) and _record_status(item) == status
        ]

    @_access_read_transaction
    def active_desktop_access_records(
        self, subjects: Iterable[SubjectRef], *, workspace_ids: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Address access facts within the current owner's read generation."""
        requested = {subject.ref() for subject in subjects}
        if not requested:
            return []
        scopes = None if workspace_ids is None else {"subnet", *(f"webspace:{item}" for item in workspace_ids)}
        facts = self._data

        def active_records():
            for bucket in ("grants", "memberships"):
                for record in facts[bucket].values():
                    if not isinstance(record, Mapping) or _record_status(record) != "active":
                        continue
                    subject = record.get("subject")
                    if isinstance(subject, Mapping):
                        kind, identifier = subject.get("kind"), subject.get("id")
                        if isinstance(kind, str) and isinstance(identifier, str):
                            scope = _dict(record.get("scope"))
                            scope_kind = str(scope.get("kind") or "")
                            address = _ref_key(scope) if scope_kind == "webspace" else scope_kind
                            yield f"{kind}:{identifier}", address, record

        committed = getattr(_ACCESS_READ_TRANSACTIONS, "active", {}).get(self._transaction_key)
        if self.path is None or committed is not facts:
            # Staged writes are mutable and must observe their own changes.
            return [dict(record) for key, scope, record in active_records()
                    if key in requested and (scopes is None or scope in scopes)]

        cached = self._committed_desktop_access
        if cached is None or cached[0] is not facts:
            by_subject: dict[str, dict[str, list[tuple[int, Mapping[str, Any]]]]] = {}
            for index, (key, scope, record) in enumerate(active_records()):
                by_subject.setdefault(key, {}).setdefault(scope, []).append((index, record))
            cached = (facts, by_subject)
            self._committed_desktop_access = cached
        ordered = []
        for key in requested:
            by_scope = cached[1].get(key, {})
            for scope in by_scope.keys() if scopes is None else scopes:
                ordered.extend(by_scope.get(scope, ()))
        ordered.sort(key=lambda item: item[0])
        return [dict(record) for _, record in ordered]

    @_access_read_transaction
    def list_audit(
        self,
        *,
        actor: SubjectRef | None = None,
        subject: SubjectRef | None = None,
        scope: ScopeRef | None = None,
        device: SubjectRef | None = None,
        session: SubjectRef | None = None,
        source: str | None = None,
        decision: str | None = None,
        event_type: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        max_items = max(1, int(limit))
        matches: list[dict[str, Any]] = []
        for raw in reversed(self._data["audit"]):
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            if actor is not None and _ref_key(item.get("actor")) != actor.ref():
                continue
            if subject is not None and _ref_key(item.get("subject")) != subject.ref():
                continue
            if scope is not None and _ref_key(item.get("scope")) != scope.ref():
                continue
            if device is not None and _ref_key(item.get("device")) != device.ref():
                continue
            if session is not None and _ref_key(item.get("session")) != session.ref():
                continue
            if source and str(item.get("source") or "") != source:
                continue
            if event_type and str(item.get("event_type") or "") != event_type:
                continue
            ts = float(item.get("ts") or 0)
            if since is not None and ts < float(since):
                continue
            if until is not None and ts > float(until):
                continue
            if decision:
                item_decision = _dict(item.get("decision"))
                if str(item_decision.get("decision") or "") != decision:
                    continue
            matches.append(item)
            if len(matches) >= max_items:
                break
        return matches


class PersonalizationAccessService:
    """Phase 1 policy/audit kernel over the Phase 0 contract records."""

    def __init__(
        self,
        store: PersonalizationAccessStore | None = None,
        *,
        owner: SubjectRef | None = None,
        access_link_denier: Callable[[str], Any] | None = None,
    ) -> None:
        self.store = store or PersonalizationAccessStore()
        self.owner = owner or SubjectRef("user", "owner")
        self.access_link_denier = access_link_denier

    def batch(self):
        return self.store.batch()

    def read_batch(self):
        return self.store.read_batch()

    def put_user(
        self,
        subject: SubjectRef,
        *,
        actor: SubjectRef | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = self.store.put_user(subject, metadata=metadata)
        self._audit(
            "user.created",
            actor=actor or SubjectRef("service", "personalization_access"),
            subject=subject,
            metadata={"user_id": subject.id},
        )
        return data

    def put_profile(self, profile: UserProfile, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_profile(profile)
        self._audit(
            "profile.updated",
            actor=actor or SubjectRef("service", "personalization_access"),
            subject=SubjectRef("user", profile.user_id),
            redacted_diff={"profile": "<redacted>"},
        )
        return data

    def delete_current_account(self, *, actor: SubjectRef) -> dict[str, Any]:
        if actor.kind != "user":
            raise PersonalizationAccessError("account deletion requires an authenticated user")
        if actor.ref() == self.owner.ref():
            raise PersonalizationAccessError(
                "the subnet owner cannot delete the account before transferring ownership"
            )
        result = self.store.delete_user_account(actor.id)
        self._audit(
            "account.deleted",
            actor=actor,
            subject=actor,
            metadata={"removed": dict(result.get("removed") or {})},
        )
        return result

    def put_preference(self, preference: Preference, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_preference(preference)
        self._audit(
            "preference.updated",
            actor=actor or preference.subject,
            subject=preference.subject,
            scope=preference.scope,
            redacted_diff={"preference": "<redacted>", "key": preference.key},
            metadata={"key": preference.key, "device_override": preference.device_override},
        )
        return data

    def list_preferences(self, subject: SubjectRef, scope: ScopeRef | None = None) -> list[dict[str, Any]]:
        return self.store.list_preferences(subject, scope=scope)

    def classify_data_zone(
        self,
        data_kind: str,
        *,
        subject: SubjectRef | None = None,
        scope: ScopeRef | None = None,
    ) -> dict[str, Any]:
        kind = str(data_kind or "").strip().lower()
        if kind in {"profile", "preference", "preferences", "memory", "conversation"}:
            zone = "user_private"
            zone_scope = scope or (ScopeRef("user_private", subject.id) if subject and subject.kind == "user" else None)
        elif kind in {"audit", "device", "device_key", "grant", "membership", "session", "user"}:
            zone = "admin_visible_metadata"
            zone_scope = scope
        else:
            zone = "shared_workspace"
            zone_scope = scope
        return {
            "data_kind": kind or "unknown",
            "zone": zone,
            "scope": zone_scope.to_dict() if zone_scope else None,
            "rules": _data_zone_rules(zone),
        }

    def profile_metadata(self, user_id: str, *, actor: SubjectRef) -> dict[str, Any]:
        subject = SubjectRef("user", str(user_id or "").strip())
        scope = ScopeRef("user_private", subject.id)
        decision = self.evaluate(actor=actor, action="profile.read.members", subject=subject, scope=scope)
        if decision.decision != "allow":
            raise PermissionError(f"profile metadata denied: {decision.reason_code or 'profile.read.members'}")
        raw = self.store.get_profile(subject.id) or {"user_id": subject.id}
        return {
            "user_id": subject.id,
            "display_name": raw.get("display_name"),
            "preferred_name": raw.get("preferred_name"),
            "locale": raw.get("locale"),
            "language": raw.get("language"),
            "timezone": raw.get("timezone"),
            "metadata_only": True,
            "data_zone": "user_private",
            "content_visible": False,
        }

    def require_user_private_content_access(
        self,
        *,
        actor: SubjectRef,
        action: str,
        subject: SubjectRef,
        resource: str | None = None,
        context: Mapping[str, Any] | None = None,
        audit_success: bool = True,
    ) -> PolicyDecision:
        if subject.kind != "user":
            raise PersonalizationAccessError(f"user subject expected: {subject.ref()}")
        scope = ScopeRef("user_private", subject.id)
        decision = self.evaluate(
            actor=actor,
            action=action,
            subject=subject,
            scope=scope,
            resource=resource,
            context=context,
            audit_success=audit_success,
        )
        if decision.decision != "allow":
            raise PermissionError(f"user-private content denied: {decision.reason_code or action}")
        if self._actor_controls_user(actor, subject):
            return decision
        denied = PolicyDecision(
            decision="deny",
            actor=actor,
            action=decision.action,
            subject=subject,
            scope=scope,
            resource=resource,
            reason_code="private_content_subject_mismatch",
            grant_ids=decision.grant_ids,
        )
        self._audit(
            "policy.deny",
            actor=actor,
            subject=subject,
            scope=scope,
            decision=denied,
            metadata={"resource": resource, "reason_code": denied.reason_code, "data_zone": "user_private"},
        )
        raise PermissionError(f"user-private content denied: {denied.reason_code}")

    def put_user_key(self, key: UserKey, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_user_key(key)
        self._audit(
            "key.user_created",
            actor=actor or SubjectRef("service", "personalization_access"),
            subject=SubjectRef("user", key.user_id),
            metadata={"key_id": key.key_id, "status": key.status},
        )
        return data

    def revoke_user_key(self, key_id: str, *, actor: SubjectRef, reason: str | None = None) -> dict[str, Any]:
        data = self.store.update_user_key(key_id, {"status": "revoked", "revoked_at": _now_ts()})
        self.store.append_revocation(
            {
                "revocation_id": f"user_key:{key_id}",
                "kind": "user_key",
                "key_id": key_id,
                "actor": actor.to_dict(),
                "reason": str(reason or "").strip() or None,
            }
        )
        self._audit(
            "key.user_revoked",
            actor=actor,
            subject=SubjectRef("user", str(data.get("user_id") or "")),
            metadata={"key_id": key_id, "reason": str(reason or "").strip() or None},
        )
        return data

    def put_device_key(self, key: DeviceKey, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_device_key(key)
        self._audit(
            "device.paired",
            actor=actor or SubjectRef("service", "personalization_access"),
            subject=SubjectRef("user", key.user_id),
            device=SubjectRef("device", key.device_id),
            metadata={"device_id": key.device_id, "key_id": key.key_id, "trust_level": key.trust_level},
        )
        return data

    def revoke_device(self, device_id: str, *, actor: SubjectRef, reason: str | None = None) -> dict[str, Any]:
        decision = self.evaluate(actor=actor, action="devices.revoke.any", subject=SubjectRef("device", device_id))
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or 'devices.revoke.any'}")
        data = self.store.update_device_key(device_id, {"status": "revoked", "revoked_at": _now_ts()})
        revoked_sessions: list[str] = []
        denier = self.access_link_denier
        if callable(denier):
            denier(device_id)
        for session in self.store.iter_sessions():
            if str(session.get("device_id") or "") != device_id:
                continue
            session_id = str(session.get("session_id") or "")
            if not session_id:
                continue
            self.store.update_session(session_id, {"status": "revoked", "revoked_at": _now_ts()})
            if callable(denier):
                denier(session_id)
            revoked_sessions.append(session_id)
        self.store.append_revocation(
            {
                "revocation_id": f"device:{device_id}",
                "kind": "device",
                "device_id": device_id,
                "actor": actor.to_dict(),
                "revoked_sessions": revoked_sessions,
                "reason": str(reason or "").strip() or None,
            }
        )
        self._audit(
            "device.revoked",
            actor=actor,
            subject=SubjectRef("user", str(data.get("user_id") or "")),
            device=SubjectRef("device", device_id),
            metadata={
                "device_id": device_id,
                "revoked_sessions": revoked_sessions,
                "reason": str(reason or "").strip() or None,
            },
        )
        return data

    def put_session(self, session: SessionKey) -> dict[str, Any]:
        data = self.store.put_session(session)
        self._audit(
            "session.created",
            actor=session.subject or SubjectRef("service", "personalization_access"),
            subject=session.subject,
            session=SubjectRef("session", session.session_id),
            metadata={"session_id": session.session_id, "device_id": session.device_id, "status": session.status},
        )
        return data

    def revoke_session(self, session_id: str, *, actor: SubjectRef, reason: str | None = None) -> dict[str, Any]:
        data = self.store.update_session(session_id, {"status": "revoked", "revoked_at": _now_ts()})
        self.store.append_revocation(
            {
                "revocation_id": f"session:{session_id}",
                "kind": "session",
                "session_id": session_id,
                "actor": actor.to_dict(),
                "reason": str(reason or "").strip() or None,
            }
        )
        self._audit(
            "session.revoked",
            actor=actor,
            subject=_subject_from_dict(_dict(data.get("subject"))) if data.get("subject") else None,
            session=SubjectRef("session", session_id),
            metadata={"session_id": session_id, "reason": str(reason or "").strip() or None},
        )
        return data

    def put_membership(self, membership: Membership, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_membership(membership)
        self._audit(
            "membership.granted",
            actor=actor or membership.issued_by or SubjectRef("service", "personalization_access"),
            subject=membership.subject,
            scope=membership.scope,
            metadata={"role": membership.role, "status": membership.status},
        )
        return data

    def put_grant(self, grant: Grant, *, actor: SubjectRef | None = None) -> dict[str, Any]:
        data = self.store.put_grant(grant)
        self._audit(
            "grant.created",
            actor=actor or grant.issued_by or SubjectRef("service", "personalization_access"),
            subject=grant.subject,
            scope=grant.scope,
            metadata={"grant_id": grant.grant_id, "role": grant.role, "capabilities": list(grant.capabilities)},
        )
        return data

    def revoke_grant(self, grant_id: str, *, actor: SubjectRef, reason: str | None = None) -> dict[str, Any]:
        data = self.store.update_grant(grant_id, {"status": "revoked", "revoked_at": _now_ts()})
        self._audit(
            "grant.revoked",
            actor=actor,
            subject=_subject_from_dict(_dict(data.get("subject"))),
            scope=_scope_from_dict(_dict(data.get("scope"))),
            metadata={"grant_id": grant_id, "reason": str(reason or "").strip() or None},
        )
        return data

    def put_invite(self, invite: Invite) -> dict[str, Any]:
        data = self.store.put_invite(invite)
        self._audit(
            "invite.created",
            actor=invite.issued_by,
            scope=invite.scope,
            metadata={"invite_id": invite.invite_id, "kind": invite.kind, "role": invite.role},
        )
        return data

    def create_guest_join_link(
        self,
        *,
        invite_id: str,
        scope: ScopeRef,
        issued_by: SubjectRef,
        expires_at: float | None,
        max_sessions: int = 50,
        max_pending_per_issuer: int = 5,
    ) -> dict[str, Any]:
        if expires_at is None:
            raise PersonalizationAccessError("guest_join_link requires expires_at")
        self._check_invite_rate(issued_by, "guest_join_link", max_pending_per_issuer)
        return self.put_invite(
            Invite(
                invite_id=invite_id,
                kind="guest_join_link",
                scope=scope,
                role="guest",
                issued_by=issued_by,
                expires_at=expires_at,
                single_use=False,
                max_sessions=max_sessions,
            )
        )

    def create_targeted_invite_link(
        self,
        *,
        invite_id: str,
        scope: ScopeRef,
        role: str,
        issued_by: SubjectRef,
        profile_hint: str,
        expires_at: float | None,
        constraints: GrantConstraint | None = None,
        max_pending_per_issuer: int = 20,
    ) -> dict[str, Any]:
        if expires_at is None:
            raise PersonalizationAccessError("targeted_invite_link requires expires_at")
        self._check_invite_rate(issued_by, "targeted_invite_link", max_pending_per_issuer)
        return self.put_invite(
            Invite(
                invite_id=invite_id,
                kind="targeted_invite_link",
                scope=scope,
                role=role,  # type: ignore[arg-type]
                issued_by=issued_by,
                profile_hint=profile_hint,
                expires_at=expires_at,
                single_use=True,
                max_sessions=1,
                constraints=constraints or GrantConstraint(),
            )
        )

    def create_desktop_join_link(
        self,
        *,
        invite_id: str,
        scope: ScopeRef,
        role: DesktopInviteRole,
        issued_by: SubjectRef,
        expires_at: float,
        max_sessions: int,
        session_ttl_seconds: int,
    ) -> dict[str, Any]:
        self._check_invite_rate(issued_by, "desktop_join_link", 5)
        return self.put_invite(
            Invite(
                invite_id=invite_id,
                kind="desktop_join_link",
                scope=scope,
                role=role,
                issued_by=issued_by,
                expires_at=expires_at,
                single_use=False,
                max_sessions=max_sessions,
                session_ttl_seconds=session_ttl_seconds,
            )
        )

    def create_device_pairing_link(
        self,
        *,
        invite_id: str,
        subject: SubjectRef,
        scope: ScopeRef,
        role: str,
        issued_by: SubjectRef,
        expires_at: float | None,
        device_id: str | None = None,
        device_name: str | None = None,
        max_pending_per_issuer: int = 20,
    ) -> dict[str, Any]:
        if subject.kind != "user":
            raise PersonalizationAccessError(f"user subject expected: {subject.ref()}")
        if expires_at is None:
            raise PersonalizationAccessError("device_pairing_link requires expires_at")
        action = "devices.add.self" if issued_by.ref() == subject.ref() else "devices.add.any"
        decision = self.evaluate(actor=issued_by, action=action, subject=subject)
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or action}")
        self._check_invite_rate(issued_by, "device_pairing_link", max_pending_per_issuer)
        invite = self.put_invite(
            Invite(
                invite_id=invite_id,
                kind="device_pairing_link",
                scope=scope,
                role=role,  # type: ignore[arg-type]
                issued_by=issued_by,
                profile_hint=subject.id,
                expires_at=expires_at,
                single_use=True,
                max_sessions=1,
            )
        )
        return self.store.update_invite(
            invite_id,
            {
                **invite,
                "subject_id": subject.id,
                "device_id": str(device_id or "").strip() or None,
                "device_name": str(device_name or "").strip() or None,
            },
        )

    def claim_device_pairing_link(
        self,
        invite_id: str,
        *,
        subject: SubjectRef,
        actor: SubjectRef | None = None,
        device_id: str,
        key_id: str | None = None,
        public_key_ref: str | None = None,
        session_id: str | None = None,
        device_name: str | None = None,
    ) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        if str(invite.get("kind") or "") != "device_pairing_link":
            raise PersonalizationAccessError(f"invite is not a device pairing link: {invite_id}")
        expected_subject_id = str(invite.get("subject_id") or invite.get("profile_hint") or "").strip()
        if expected_subject_id and subject.id != expected_subject_id:
            raise PersonalizationAccessError("device pairing subject mismatch")
        clean_device_id = str(device_id or invite.get("device_id") or "").strip()
        if not clean_device_id:
            raise PersonalizationAccessError("device_id is required for device pairing")
        clean_session_id = str(session_id or clean_device_id).strip()
        accepted = self.claim_invite(
            invite_id,
            accepted_by=subject,
            actor=actor or subject,
            session_id=clean_session_id,
            create_grant=False,
        )
        self.put_user(subject, actor=actor or subject)
        key = DeviceKey(
            user_id=subject.id,
            device_id=clean_device_id,
            key_id=str(key_id or f"device:{clean_device_id}").strip(),
            public_key_ref=str(public_key_ref or f"local-device:{clean_device_id}").strip(),
            trust_level="trusted",
            created_at=_now_ts(),
            last_used_at=_now_ts(),
        )
        device = self.put_device_key(key, actor=actor or subject)
        session = self.put_session(
            SessionKey(
                session_id=clean_session_id,
                key_id=key.key_id,
                subject=subject,
                device_id=clean_device_id,
                expires_at=accepted.get("expires_at"),
            )
        )
        data = self.store.update_invite(
            invite_id,
            {
                "paired_device_id": clean_device_id,
                "device_name": str(device_name or invite.get("device_name") or "").strip() or None,
                "session_id": clean_session_id,
            },
        )
        self._audit(
            "device.pairing_completed",
            actor=actor or subject,
            subject=subject,
            scope=_scope_from_dict(_dict(data.get("scope"))),
            device=SubjectRef("device", clean_device_id),
            session=SubjectRef("session", clean_session_id),
            metadata={"invite_id": invite_id, "device_id": clean_device_id, "session_id": clean_session_id},
        )
        return {"invite": data, "device": device, "session": session}

    def create_admin_recovery_link(
        self,
        *,
        invite_id: str,
        recovery_id: str,
        subject: SubjectRef,
        scope: ScopeRef,
        issued_by: SubjectRef,
        expires_at: float | None,
        replacement_device_id: str | None = None,
        revoked_device_ids: tuple[str, ...] = (),
        reason: str | None = None,
        max_pending_per_issuer: int = 20,
    ) -> dict[str, Any]:
        if subject.kind != "user":
            raise PersonalizationAccessError(f"user subject expected: {subject.ref()}")
        if expires_at is None:
            raise PersonalizationAccessError("admin_recovery_link requires expires_at")
        decision = self.evaluate(actor=issued_by, action="devices.add.any", subject=subject)
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or 'devices.add.any'}")
        self._check_invite_rate(issued_by, "admin_recovery_link", max_pending_per_issuer)
        recovery = self.put_recovery_action(
            RecoveryAction(
                recovery_id=recovery_id,
                subject=subject,
                issued_by=issued_by,
                replacement_device_id=replacement_device_id,
                revoked_device_ids=revoked_device_ids,
                reason=reason,
                created_at=_now_ts(),
            )
        )
        invite = self.put_invite(
            Invite(
                invite_id=invite_id,
                kind="admin_recovery_link",
                scope=scope,
                role="member",
                issued_by=issued_by,
                profile_hint=subject.id,
                expires_at=expires_at,
                single_use=True,
                max_sessions=1,
            )
        )
        data = self.store.update_invite(
            invite_id,
            {
                **invite,
                "subject_id": subject.id,
                "recovery_id": recovery_id,
                "replacement_device_id": str(replacement_device_id or "").strip() or None,
                "revoked_device_ids": list(revoked_device_ids),
                "reason": str(reason or "").strip() or None,
            },
        )
        return {"invite": data, "recovery": recovery}

    def complete_admin_recovery_link(
        self,
        invite_id: str,
        *,
        subject: SubjectRef,
        actor: SubjectRef | None = None,
        replacement_device_id: str,
        key_id: str | None = None,
        public_key_ref: str | None = None,
        session_id: str | None = None,
        revoke_device_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        if str(invite.get("kind") or "") != "admin_recovery_link":
            raise PersonalizationAccessError(f"invite is not an admin recovery link: {invite_id}")
        expected_subject_id = str(invite.get("subject_id") or invite.get("profile_hint") or "").strip()
        if expected_subject_id and subject.id != expected_subject_id:
            raise PersonalizationAccessError("recovery subject mismatch")
        clean_device_id = str(replacement_device_id or invite.get("replacement_device_id") or "").strip()
        if not clean_device_id:
            raise PersonalizationAccessError("replacement_device_id is required for admin recovery")
        clean_session_id = str(session_id or clean_device_id).strip()
        issued_by = _subject_from_dict(_dict(invite.get("issued_by")))
        admin_actor = actor or issued_by
        accepted = self.claim_invite(
            invite_id,
            accepted_by=subject,
            actor=subject,
            session_id=clean_session_id,
            create_grant=False,
        )
        self.put_user(subject, actor=admin_actor)
        key = DeviceKey(
            user_id=subject.id,
            device_id=clean_device_id,
            key_id=str(key_id or f"device:{clean_device_id}").strip(),
            public_key_ref=str(public_key_ref or f"local-device:{clean_device_id}").strip(),
            trust_level="trusted",
            created_at=_now_ts(),
            last_used_at=_now_ts(),
        )
        device = self.put_device_key(key, actor=admin_actor)
        session = self.put_session(
            SessionKey(
                session_id=clean_session_id,
                key_id=key.key_id,
                subject=subject,
                device_id=clean_device_id,
                expires_at=accepted.get("expires_at"),
            )
        )
        revoked_devices: list[str] = []
        for item in [*list(revoke_device_ids), *list(_list(invite.get("revoked_device_ids")))]:
            old_device_id = str(item or "").strip()
            if not old_device_id or old_device_id in revoked_devices:
                continue
            if self.store.get_device_key(old_device_id):
                self.revoke_device(old_device_id, actor=admin_actor, reason="admin_recovery")
                revoked_devices.append(old_device_id)
        recovery_id = str(invite.get("recovery_id") or "").strip()
        recovery = self.complete_recovery_action(recovery_id, actor=admin_actor) if recovery_id else None
        data = self.store.update_invite(
            invite_id,
            {
                "replacement_device_id": clean_device_id,
                "session_id": clean_session_id,
                "revoked_device_ids": revoked_devices,
            },
        )
        self._audit(
            "admin_recovery.completed",
            actor=admin_actor,
            subject=subject,
            scope=_scope_from_dict(_dict(data.get("scope"))),
            device=SubjectRef("device", clean_device_id),
            session=SubjectRef("session", clean_session_id),
            metadata={
                "invite_id": invite_id,
                "recovery_id": recovery_id or None,
                "replacement_device_id": clean_device_id,
                "revoked_device_ids": revoked_devices,
            },
        )
        return {"invite": data, "recovery": recovery, "device": device, "session": session}

    def preview_invite(self, invite_id: str, *, expected_scope: ScopeRef | None = None) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        scope = _scope_from_dict(_dict(invite.get("scope")))
        if expected_scope is not None and scope.ref() != expected_scope.ref():
            raise PersonalizationAccessError(f"invite scope mismatch: {invite_id}")
        status = _record_status(invite)
        can_accept = status == "pending" and _not_expired(invite, now=_now_ts())
        preview = {
            "invite_id": invite_id,
            "kind": invite.get("kind"),
            "scope": scope.to_dict(),
            "role": invite.get("role"),
            "expires_at": invite.get("expires_at"),
            "profile_hint": invite.get("profile_hint"),
            "subject_id": invite.get("subject_id"),
            "device_id": invite.get("device_id") or invite.get("replacement_device_id"),
            "device_name": invite.get("device_name"),
            "recovery_id": invite.get("recovery_id"),
            "revoked_device_ids": list(_list(invite.get("revoked_device_ids"))),
            "requires_acceptance": True,
            "status": status,
            "can_accept": can_accept,
            "claim_count": int(invite.get("claim_count") or 0),
            "max_sessions": int(invite.get("max_sessions") or 1),
        }
        if "session_ttl_seconds" in invite:
            preview["session_ttl_seconds"] = invite["session_ttl_seconds"]
        return preview

    def claim_invite(
        self,
        invite_id: str,
        *,
        accepted_by: SubjectRef,
        actor: SubjectRef | None = None,
        expected_scope: ScopeRef | None = None,
        session_id: str | None = None,
        create_grant: bool = True,
    ) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        now = _now_ts()
        scope = _scope_from_dict(_dict(invite.get("scope")))
        if expected_scope is not None and scope.ref() != expected_scope.ref():
            raise PersonalizationAccessError(f"invite scope mismatch: {invite_id}")
        if _record_status(invite) != "pending":
            raise PersonalizationAccessError(f"invite is not pending: {invite_id}")
        if not _not_expired(invite, now=now):
            self.store.update_invite(invite_id, {"status": "expired"})
            raise PersonalizationAccessError(f"invite expired: {invite_id}")
        claims = [dict(item) for item in _list(invite.get("claims")) if isinstance(item, Mapping)]
        max_sessions = max(1, int(invite.get("max_sessions") or 1))
        if len(claims) >= max_sessions:
            self.store.update_invite(invite_id, {"status": "accepted"})
            raise PersonalizationAccessError(f"invite session limit reached: {invite_id}")
        kind = str(invite.get("kind") or "")
        if kind == "guest_join_link" and accepted_by.kind == "user":
            raise PersonalizationAccessError("guest_join_link cannot bind a personal profile")
        if kind == "desktop_join_link" and (
            accepted_by.kind != "session" or accepted_by.id != session_id
        ):
            raise PersonalizationAccessError("desktop_join_link requires a participation session")
        claim = {
            "subject": accepted_by.to_dict(),
            "accepted_at": now,
        }
        clean_session_id = str(session_id or "").strip() or None
        if clean_session_id:
            claim["session_id"] = clean_session_id
        claims.append(claim)
        single_use = bool(invite.get("single_use", True))
        new_status = "accepted" if single_use or len(claims) >= max_sessions else "pending"
        data = self.store.update_invite(
            invite_id,
            {
                "status": new_status,
                "accepted_by": accepted_by.to_dict(),
                "accepted_at": now,
                "claim_count": len(claims),
                "claims": claims,
            },
        )
        grant_id: str | None = None
        if create_grant:
            grant_id = self._issue_invite_grant(
                data, accepted_by=accepted_by, actor=actor or accepted_by, session_id=clean_session_id, accepted_at=now,
            )
        self._audit(
            "invite.accepted",
            actor=actor or accepted_by,
            subject=accepted_by,
            scope=scope,
            session=SubjectRef("session", clean_session_id) if clean_session_id else None,
            metadata={"invite_id": invite_id, "kind": data.get("kind"), "grant_id": grant_id},
        )
        return data

    def bind_session_to_profile(
        self,
        *,
        session_id: str,
        subject: SubjectRef,
        actor: SubjectRef,
        profile: UserProfile | None = None,
    ) -> dict[str, Any]:
        if subject.kind != "user":
            raise PersonalizationAccessError(f"user subject expected: {subject.ref()}")
        self.put_user(subject, actor=actor)
        if profile is not None:
            self.put_profile(profile, actor=actor)
        existing = self.store.get_session(session_id)
        patch = {"subject": subject.to_dict(), "status": "active"}
        if existing is None:
            data = self.put_session(SessionKey(session_id=session_id, key_id=f"profile-bind:{session_id}", subject=subject))
        else:
            data = self.store.update_session(session_id, patch)
        self._audit(
            "session.bound",
            actor=actor,
            subject=subject,
            session=SubjectRef("session", session_id),
            metadata={"session_id": session_id},
        )
        return data

    def revoke_invite(
        self,
        invite_id: str,
        *,
        actor: SubjectRef,
        reason: str | None = None,
        deny_access_link: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        data = self.store.update_invite(invite_id, {"status": "revoked", "revoked_at": _now_ts()})
        revoked_grants: list[str] = []
        for grant in self.store.iter_grants():
            metadata = _dict(grant.get("metadata"))
            grant_id = str(grant.get("grant_id") or "")
            if metadata.get("invite_id") != invite_id and not grant_id.startswith(f"invite:{invite_id}:"):
                continue
            self.revoke_grant(grant_id, actor=actor, reason=reason or "invite_revoked")
            revoked_grants.append(grant_id)
        revoked_sessions: list[str] = []
        denier = deny_access_link or self.access_link_denier
        for claim in _list(data.get("claims")):
            claim_data = _dict(claim)
            session_id = str(claim_data.get("session_id") or "").strip()
            if not session_id:
                subject = _dict(claim_data.get("subject"))
                if str(subject.get("kind") or "") == "session":
                    session_id = str(subject.get("id") or "").strip()
            if not session_id:
                continue
            if self.store.get_session(session_id):
                self.revoke_session(session_id, actor=actor, reason=reason or "invite_revoked")
            if callable(denier):
                denier(session_id)
            revoked_sessions.append(session_id)
        self._audit(
            "invite.revoked",
            actor=actor,
            scope=_scope_from_dict(_dict(data.get("scope"))),
            metadata={
                "invite_id": invite_id,
                "reason": str(reason or "").strip() or None,
                "revoked_grants": revoked_grants,
                "revoked_sessions": revoked_sessions,
            },
        )
        return data

    def revoke_guest_join_sessions(
        self,
        invite_id: str,
        *,
        actor: SubjectRef,
        reason: str | None = None,
        deny_access_link: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        invite = self.store.get_invite(invite_id)
        if invite is None:
            raise PersonalizationAccessError(f"invite not found: {invite_id}")
        if invite.get("kind") not in {"guest_join_link", "desktop_join_link"}:
            raise PersonalizationAccessError(f"invite is not a guest join link: {invite_id}")
        return self.revoke_invite(invite_id, actor=actor, reason=reason, deny_access_link=deny_access_link)

    def _check_invite_rate(self, issued_by: SubjectRef, kind: str, max_pending: int) -> None:
        if max_pending <= 0:
            return
        now = _now_ts()
        count = 0
        for invite in self.store.iter_invites():
            if str(invite.get("kind") or "") != kind:
                continue
            if _ref_key(invite.get("issued_by")) != issued_by.ref():
                continue
            if not _not_expired(invite, now=now):
                continue
            count += 1
        if count >= max_pending:
            raise PersonalizationAccessError(f"pending invite rate limit reached for {issued_by.ref()}")

    def _issue_invite_grant(
        self,
        invite: Mapping[str, Any],
        *,
        accepted_by: SubjectRef,
        actor: SubjectRef,
        session_id: str | None,
        accepted_at: float,
    ) -> str:
        invite_id = str(invite.get("invite_id") or "")
        kind = str(invite.get("kind") or "")
        role = str(invite.get("role") or "guest")
        scope = _scope_from_dict(_dict(invite.get("scope")))
        grant_id = f"invite:{invite_id}:{accepted_by.ref()}"
        session_expires_at = invite.get("expires_at")
        if kind == "desktop_join_link" and invite.get("session_ttl_seconds") is not None:
            session_expires_at = accepted_at + invite["session_ttl_seconds"]
        constraints = _grant_constraint_from_dict(
            _dict(invite.get("constraints")), fallback_expires_at=session_expires_at,
        )
        grant = Grant(
            grant_id=grant_id,
            subject=accepted_by,
            scope=scope,
            role=role if scope.kind != "webspace" else None,  # type: ignore[arg-type]
            capabilities=("workspace.read", "workspace.write") if scope.kind == "webspace" else (),
            constraints=constraints,
            issued_by=actor,
        )
        self.put_grant(grant, actor=actor)
        metadata = {
            "invite_id": invite_id,
            "invite_kind": kind,
            "session_id": session_id,
            "desktop_participation_only": scope.kind == "webspace",
        }
        if kind == "desktop_join_link":
            metadata["desktop_role"] = role
        self.store.update_grant(grant_id, {"metadata": metadata})
        if accepted_by.kind == "user" and scope.kind != "webspace":
            self.put_user(accepted_by, actor=actor)
            self.put_membership(
                Membership(
                    subject=accepted_by,
                    scope=scope,
                    role=role,  # type: ignore[arg-type]
                    grant_id=f"membership:{grant_id}",
                    issued_by=actor,
                    expires_at=invite.get("expires_at"),
                ),
                actor=actor,
            )
        if session_id:
            existing = self.store.get_session(session_id)
            patch = {"subject": accepted_by.to_dict(), "status": "active"}
            if existing is None:
                self.put_session(
                    SessionKey(
                        session_id=session_id,
                        key_id=f"invite:{invite_id}",
                        subject=accepted_by,
                        device_id=session_id if scope.kind != "webspace" else None,
                        expires_at=session_expires_at,
                    )
                )
            else:
                self.store.update_session(session_id, patch)
        return grant_id

    def grant_role_preset(
        self,
        *,
        subject: SubjectRef,
        scope: ScopeRef,
        role: str,
        actor: SubjectRef,
        expires_at: float | None = None,
    ) -> dict[str, Any]:
        decision = self.evaluate(actor=actor, action="memberships.grant", subject=subject, scope=scope)
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or 'memberships.grant'}")
        grant_id = f"grant:{scope.ref()}:{subject.ref()}:{role}:{uuid4().hex}"
        grant = Grant(
            grant_id=grant_id,
            subject=subject,
            scope=scope,
            role=role,  # type: ignore[arg-type]
            constraints=GrantConstraint(expires_at=expires_at),
            issued_by=actor,
        )
        grant_data = self.put_grant(grant, actor=actor)
        membership = Membership(
            subject=subject,
            scope=scope,
            role=role,  # type: ignore[arg-type]
            grant_id=f"membership:{grant_id}",
            issued_by=actor,
            expires_at=expires_at,
        )
        membership_data = self.put_membership(membership, actor=actor)
        self.put_user(subject, actor=actor, metadata={"source": "admin_grant"})
        return {"grant": grant_data, "membership": membership_data}

    def admin_summary(
        self, *, actor: SubjectRef, audit_limit: int = 50, include_audit: bool = True
    ) -> dict[str, Any]:
        # Root MCP records the admitted read. Avoid adding one successful
        # policy event per visible widget while preserving denied-read audit.
        decision = self.evaluate(actor=actor, action="users.manage", audit_success=False)
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or 'users.manage'}")
        snapshot = self.store.snapshot(
            buckets=("users", "profiles", "device_keys", "sessions", "memberships", "grants", "invites", "recovery_actions")
        )

        def values(bucket: str) -> list[dict[str, Any]]:
            raw = snapshot.get(bucket)
            if not isinstance(raw, Mapping):
                return []
            return [dict(item) for item in raw.values() if isinstance(item, Mapping)]

        profiles: list[dict[str, Any]] = []
        for item in values("profiles"):
            profiles.append(
                {
                    "user_id": item.get("user_id"),
                    "display_name": item.get("display_name"),
                    "preferred_name": item.get("preferred_name"),
                    "locale": item.get("locale"),
                    "language": item.get("language"),
                    "timezone": item.get("timezone"),
                    "metadata_only": True,
                }
            )
        return {
            "users": values("users"),
            "profiles": profiles,
            "devices": values("device_keys"),
            "sessions": values("sessions"),
            "memberships": values("memberships"),
            "grants": values("grants"),
            "invites": values("invites"),
            "recovery_actions": values("recovery_actions"),
            "audit": self.store.list_audit(limit=audit_limit) if include_audit else [],
        }

    def admin_audit(self, *, actor: SubjectRef, audit_limit: int = 50) -> list[dict[str, Any]]:
        """Read the bounded audit tail without materializing the full admin directory."""
        decision = self.evaluate(actor=actor, action="users.manage", audit_success=False)
        if decision.decision != "allow":
            raise PermissionError(f"policy denied: {decision.reason_code or 'users.manage'}")
        return self.store.list_audit(limit=max(1, min(int(audit_limit), 200)))

    def put_recovery_action(self, action: RecoveryAction) -> dict[str, Any]:
        data = self.store.put_recovery_action(action)
        self._audit(
            "recovery.started",
            actor=action.issued_by,
            subject=action.subject,
            metadata={"recovery_id": action.recovery_id, "replacement_device_id": action.replacement_device_id},
        )
        return data

    def complete_recovery_action(self, recovery_id: str, *, actor: SubjectRef) -> dict[str, Any]:
        action = self.store.get_recovery_action(recovery_id)
        if action is None:
            raise PersonalizationAccessError(f"recovery action not found: {recovery_id}")
        if _record_status(action) != "pending":
            raise PersonalizationAccessError(f"recovery action is not pending: {recovery_id}")
        data = self.store.update_recovery_action(recovery_id, {"status": "accepted", "completed_at": _now_ts()})
        self._audit(
            "recovery.completed",
            actor=actor,
            subject=_subject_from_dict(_dict(data.get("subject"))),
            metadata={"recovery_id": recovery_id, "replacement_device_id": data.get("replacement_device_id")},
        )
        return data

    @_access_transaction
    def evaluate(
        self,
        *,
        actor: SubjectRef,
        action: str,
        subject: SubjectRef | None = None,
        scope: ScopeRef | None = None,
        resource: str | None = None,
        context: Mapping[str, Any] | None = None,
        audit_success: bool = True,
    ) -> PolicyDecision:
        capability = validate_capability(action)
        context_data = _dict(context)
        now = _now_ts()
        actor_for_policy = actor
        session_ref: SubjectRef | None = None
        device_ref: SubjectRef | None = None
        if actor.kind == "session":
            session_ref = actor
            session_record = self.store.get_session(actor.id)
            if session_record is None or _record_status(session_record) != "active" or not _not_expired(
                session_record, now=now
            ):
                decision = PolicyDecision(
                    decision="deny",
                    actor=actor,
                    action=capability,
                    subject=subject,
                    scope=scope,
                    resource=resource,
                    reason_code="inactive_session",
                )
                self._audit(
                    "policy.deny",
                    actor=actor,
                    subject=subject,
                    scope=scope,
                    session=session_ref,
                    decision=decision,
                    metadata={"resource": resource, "reason_code": decision.reason_code},
                )
                return decision
            session_subject = _dict(session_record.get("subject"))
            if session_subject:
                actor_for_policy = _subject_from_dict(session_subject)
            device_id = str(session_record.get("device_id") or "").strip()
            if device_id:
                device_ref = SubjectRef("device", device_id)
                device_record = self.store.get_device_key(device_id)
                if device_record and _record_status(device_record) != "active":
                    decision = PolicyDecision(
                        decision="deny",
                        actor=actor,
                        action=capability,
                        subject=subject,
                        scope=scope,
                        resource=resource,
                        reason_code="inactive_device",
                    )
                    self._audit(
                        "policy.deny",
                        actor=actor,
                        subject=subject,
                        scope=scope,
                        device=device_ref,
                        session=session_ref,
                        decision=decision,
                        metadata={"resource": resource, "reason_code": decision.reason_code},
                    )
                    return decision
        decision = self._evaluate_without_audit(
            actor=actor_for_policy,
            action=capability,
            subject=subject,
            scope=scope,
            resource=resource,
            context=context_data,
            now=now,
        )
        if actor_for_policy.ref() != actor.ref():
            decision = PolicyDecision(
                decision=decision.decision,
                actor=actor,
                action=decision.action,
                subject=decision.subject,
                scope=decision.scope,
                resource=decision.resource,
                reason_code=decision.reason_code,
                grant_ids=decision.grant_ids,
                trace_id=decision.trace_id,
            )
        if decision.decision != "allow" or audit_success:
            self._audit(
                f"policy.{decision.decision}",
                actor=actor,
                subject=subject,
                scope=scope,
                device=device_ref,
                session=session_ref,
                decision=decision,
                metadata={"resource": resource, "reason_code": decision.reason_code},
            )
        else:
            _record_successful_read_audit_suppressed(decision.action)
        return decision

    def list_audit(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.store.list_audit(**kwargs)

    def _evaluate_without_audit(
        self,
        *,
        actor: SubjectRef,
        action: str,
        subject: SubjectRef | None,
        scope: ScopeRef | None,
        resource: str | None,
        context: Mapping[str, Any],
        now: float,
    ) -> PolicyDecision:
        if actor.ref() == self.owner.ref():
            return PolicyDecision(
                decision="allow",
                actor=actor,
                action=action,
                subject=subject,
                scope=scope,
                resource=resource,
                reason_code="owner_implicit_subnet_admin",
            )
        for record in [*self.store.iter_grants(), *self.store.iter_memberships()]:
            if not _not_expired(record, now=now):
                continue
            if _ref_key(record.get("subject")) != actor.ref():
                continue
            if not _scope_matches(_dict(record.get("scope")), scope):
                continue
            if not self._action_allowed_by_record(record, action):
                continue
            constraints = _dict(record.get("constraints"))
            requires_approval_for = set(str(item) for item in _list(constraints.get("requires_approval_for")))
            if action in requires_approval_for and not str(context.get("approval_id") or "").strip():
                return PolicyDecision(
                    decision="deny",
                    actor=actor,
                    action=action,
                    subject=subject,
                    scope=scope,
                    resource=resource,
                    reason_code="approval_required",
                    grant_ids=tuple(str(record.get("grant_id") or "") for _ in [0] if record.get("grant_id")),
                )
            return PolicyDecision(
                decision="allow",
                actor=actor,
                action=action,
                subject=subject,
                scope=scope,
                resource=resource,
                reason_code="grant_capability",
                grant_ids=tuple(str(record.get("grant_id") or "") for _ in [0] if record.get("grant_id")),
            )
        if (
            subject is not None
            and actor.ref() == subject.ref()
            and (scope is None or scope.kind == "user_private")
            and action in {
            "profile.read.self",
            "profile.write.self",
            "preferences.read.self",
            "preferences.write.self",
            }
        ):
            return PolicyDecision(
                decision="allow",
                actor=actor,
                action=action,
                subject=subject,
                scope=scope,
                resource=resource,
                reason_code="self_profile_preference",
            )
        return PolicyDecision(
            decision="deny",
            actor=actor,
            action=action,
            subject=subject,
            scope=scope,
            resource=resource,
            reason_code="missing_capability",
        )

    def _action_allowed_by_record(self, record: Mapping[str, Any], action: str) -> bool:
        capabilities = set(str(item) for item in _list(record.get("capabilities")))
        role = str(record.get("role") or "").strip()
        if role:
            capabilities.update(ROLE_PRESET_CAPABILITIES.get(role, ()))
        if action in capabilities:
            return True
        prefix = action.split(".", 1)[0] + ".*"
        return prefix in capabilities

    def _actor_controls_user(self, actor: SubjectRef, subject: SubjectRef) -> bool:
        if actor.ref() == subject.ref():
            return True
        if actor.kind == "session":
            session = self.store.get_session(actor.id)
            return _ref_key(_dict((session or {}).get("subject"))) == subject.ref()
        if actor.kind == "device":
            device = self.store.get_device_key(actor.id)
            return str((device or {}).get("user_id") or "").strip() == subject.id
        return False

    def _audit(
        self,
        event_type: str,
        *,
        actor: SubjectRef,
        subject: SubjectRef | None = None,
        scope: ScopeRef | None = None,
        device: SubjectRef | None = None,
        session: SubjectRef | None = None,
        decision: PolicyDecision | None = None,
        redacted_diff: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_metadata = {key: value for key, value in dict(metadata or {}).items() if value is not None}
        record = AuditRecord(
            audit_id=f"audit-{uuid4().hex}",
            event_type=event_type,
            actor=actor,
            subject=subject,
            scope=scope,
            device=device,
            session=session,
            source="personalization_access",
            decision=decision,
            redacted_diff=redacted_diff or {},
            metadata=clean_metadata,
            ts=_now_ts(),
        )
        return self.store.append_audit(record)


__all__ = [
    "PersonalizationAccessError",
    "PersonalizationAccessService",
    "PersonalizationAccessStore",
    "personalization_access_diagnostics",
]
