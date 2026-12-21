"""Desktop admission and system rights, independent of Application UI roles."""

from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import asyncio
import hashlib
import hmac
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Iterable, Mapping, TYPE_CHECKING

from adaos.domain.invocation import InvocationPrincipal
from adaos.domain.personalization_access import (
    MAX_DESKTOP_SESSION_SECONDS, DesktopInviteRole, Grant, GrantConstraint, ScopeRef, SubjectRef,
)
from adaos.services.application_launcher_events import (
    APPLICATION_ACCESS_CHANGED_TOPIC,
    APPLICATION_CATALOG_CHANGED_TOPICS,
    APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC,
    WORKSPACE_APPLICATION_LAUNCHER_TOPICS,
    WORKSPACE_APPLICATION_LAYOUT_CHANGED_TOPIC,
)
from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessError
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.runtime_identity import runtime_instance_id

if TYPE_CHECKING:
    from adaos.services.workspaces.index import WebspaceManifest


ADMIN_ROLES = frozenset({"owner", "co_owner", "admin"})
DESKTOP_PERMISSIONS = {
    "desktop.rename": "Rename desktop",
    "desktop.applications.pin": "Pin applications",
    "desktop.widgets.pin": "Pin widgets",
    "desktop.layout.reorder": "Reorder icons and widgets",
    "desktop.layout.customize": "Customize desktop appearance",
    "endpoint.rename": "Rename own endpoint",
}
ADMIN_COMMANDS = frozenset({
    "desktop.webspace.create", "desktop.webspace.rename", "desktop.webspace.update",
    "desktop.webspace.delete", "desktop.webspace.set_home", "desktop.webspace.set_home_current",
    "desktop.webspace.reload", "desktop.webspace.reset", "desktop.webspace.restore",
    "desktop.webspace.backup", "desktop.webspace.ensure_dev", "desktop.webspace.refresh",
    "desktop.webspace.share", "desktop.webspace.revoke", "desktop.webspace.access.set",
})
_CREDENTIAL_PREFIX = "adaos-desktop-v1."
_DESKTOP_DATA_TOPICS = ("webio.stream.", "webio.yjs.")


def _active(record: Mapping[str, Any], now: float) -> bool:
    if record.get("status", "active") != "active" or record.get("revoked_at") is not None:
        return False
    constraints = record.get("constraints") or {}
    expiry = record.get("expires_at")
    if expiry is None:
        expiry = constraints.get("expires_at")
    if expiry is not None:
        try:
            return math.isfinite(float(expiry)) and float(expiry) > now
        except (ValueError, TypeError):
            return False
    return True


@dataclass(frozen=True)
class DesktopPrincipal:
    actor: SubjectRef
    session_id: str | None = None
    expires_at: float | None = None


@dataclass(frozen=True, slots=True)
class DesktopNavigationAccess:
    """Private request binding, not a retained access decision or credential."""

    principal: DesktopPrincipal
    subjects: tuple[SubjectRef, ...]
    administer: bool = False


def _record_matches_desktop(record: Mapping[str, Any], desktop_id: str | None) -> bool:
    scope = record.get("scope") or {}
    if scope.get("kind") == "webspace" and (not desktop_id or scope.get("id") != desktop_id):
        return False
    allowed_scopes = (record.get("constraints") or {}).get("allowed_scopes") or []
    return not allowed_scopes or {"kind": "webspace", "id": desktop_id} in allowed_scopes


def _record_permits(record: Mapping[str, Any], *, administer: bool = False,
                    capability: str | None = None) -> bool:
    role = record.get("role")
    # Participation links never grant system administration merely because
    # their historical preset has a privileged display name.
    admin = role in ADMIN_ROLES and not (record.get("metadata") or {}).get("desktop_participation_only")
    if capability:
        return admin or capability in (record.get("capabilities") or ())
    if administer:
        return admin
    return bool(role or "workspace.read" in (record.get("capabilities") or ()))


@dataclass(frozen=True, slots=True)
class DesktopCatalogPolicy:
    """One request-local committed policy observation, not an access lease."""

    actor: SubjectRef
    subjects: tuple[SubjectRef, ...]
    owner: bool
    limit: frozenset[str] | None
    records: tuple[Mapping[str, Any], ...]

    def permits(self, desktop_id: str | None, *, administer: bool = False,
                capability: str | None = None) -> bool:
        if self.owner:
            return True
        if self.limit is not None and (not desktop_id or desktop_id not in self.limit):
            return False
        records = tuple(record for record in self.records if _record_matches_desktop(record, desktop_id))
        if capability and not any(_record_permits(record) for record in records):
            return False
        return any(_record_permits(record, administer=administer, capability=capability) for record in records)

    def addresses(self) -> tuple[str, ...] | None:
        """None = unrestricted read, () = no eligible Workspace addresses."""
        if self.owner:
            return None
        records = tuple(record for record in self.records if _record_permits(record))
        if not records or self.limit == frozenset():
            return ()
        if self.limit is None and any(
            (record.get("scope") or {}).get("kind") == "subnet"
            and not (record.get("constraints") or {}).get("allowed_scopes")
            for record in records
        ):
            return None
        candidates = set(self.limit or ())
        if self.limit is None:
            for record in records:
                scope = record.get("scope") or {}
                if scope.get("kind") == "webspace" and isinstance(scope.get("id"), str):
                    candidates.add(scope["id"])
                for allowed_scope in (record.get("constraints") or {}).get("allowed_scopes") or ():
                    if (isinstance(allowed_scope, Mapping) and allowed_scope.get("kind") == "webspace"
                            and isinstance(allowed_scope.get("id"), str)):
                        candidates.add(allowed_scope["id"])
        return tuple(sorted(desktop_id for desktop_id in candidates if desktop_id
                            and any(_record_matches_desktop(record, desktop_id) for record in records)))

    def filter_items(self, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        scope = next((subject.ref() for subject in self.subjects if subject.kind == "user"), self.actor.ref())
        result = []
        for item in items:
            target = str(item.get("id") or item.get("webspace_id") or "")
            if self.permits(target):
                result.append({**item, "can_administer": self.permits(target, administer=True),
                               "permissions": {name: self.permits(target, capability=name) for name in DESKTOP_PERMISSIONS},
                               "personalization_scope": scope})
        return result


class DesktopAccessService:
    def __init__(self, access: PersonalizationAccessService | None = None, *, subnet_id: str | None = None):
        if access is None:
            from adaos.services.personalization_runtime import personalization_access_service
            access = personalization_access_service()
        self.access = access
        self.subnet_id = subnet_id

    def _subjects(self, principal: DesktopPrincipal) -> tuple[SubjectRef, ...]:
        if principal.expires_at is not None and principal.expires_at <= time.time():
            raise CallerAccessDenied("desktop_credential_expired")
        actor = principal.actor
        session_id = principal.session_id or (actor.id if actor.kind == "session" else None)
        if not session_id:
            return (actor,)
        record = self.access.store.get_session(session_id)
        if not record or not _active(record, time.time()):
            raise CallerAccessDenied("desktop_session_inactive")
        subjects = [SubjectRef("session", session_id)]
        bound = record.get("subject") or {}
        if bound.get("kind") and bound.get("id"):
            subject = SubjectRef(bound["kind"], bound["id"])
            if actor.kind != "session" and actor != subject:
                raise CallerAccessDenied("desktop_session_subject_mismatch")
            if subject not in subjects:
                subjects.append(subject)
        device_id = record.get("device_id")
        if device_id:
            device = self.access.store.get_device_key(device_id)
            if not device or not _active(device, time.time()):
                raise CallerAccessDenied("desktop_session_device_inactive")
        return tuple(subjects)

    def invocation_subject(self, principal: DesktopPrincipal) -> tuple[SubjectRef, str | None]:
        """Resolve the *current* purpose-bound actor's policy subject.

        Reuse Desktop's existing active-session, bound-subject and device
        checks. The launch reference is not a replacement for any of them.
        """
        subjects = self._subjects(principal)
        session_id = principal.session_id or (principal.actor.id if principal.actor.kind == "session" else None)
        return subjects[-1], f"session:{session_id}" if session_id else None

    def invocation_principal(self, principal: DesktopPrincipal) -> InvocationPrincipal:
        subject, session_ref = self.invocation_subject(principal)
        return InvocationPrincipal(principal.actor, subject, session_ref, session_ref or principal.actor.ref())

    def _records(self, subjects: tuple[SubjectRef, ...], desktop_id: str | None, *, catalog: bool = False):
        workspace_ids = (desktop_id,) if desktop_id else ()
        for record in self.access.store.active_desktop_access_records(
            subjects, workspace_ids=None if catalog else workspace_ids,
        ):
            if not _active(record, time.time()):
                continue
            scope = record.get("scope") or {}
            if scope.get("kind") == "subnet":
                from adaos.services.personalization_runtime import current_subnet_id
                # A grant for another subnet must never become a wildcard.
                if scope.get("id") != (self.subnet_id or current_subnet_id()):
                    continue
            elif scope.get("kind") != "webspace":
                continue
            if not catalog and not _record_matches_desktop(record, desktop_id):
                continue
            linked_id = str(record.get("grant_id") or "")
            if linked_id.startswith("membership:"):
                linked = self.access.store.get_grant(linked_id[len("membership:"):])
                if not linked or not _active(linked, time.time()):
                    continue
                record["metadata"] = linked.get("metadata") or {}
                record["capabilities"] = linked.get("capabilities") or []
            metadata = record.get("metadata") or {}
            invite_id = metadata.get("invite_id")
            if invite_id:
                invite = self.access.store.get_invite(invite_id)
                if not invite or invite.get("status") == "revoked":
                    continue
                if invite.get("status") == "expired" and "session_ttl_seconds" not in invite:
                    continue
                if (invite.get("scope") or {}).get("kind") == "webspace":
                    record["metadata"] = {**metadata, "desktop_participation_only": True}
            yield record

    def _desktop_limit(self, subjects: tuple[SubjectRef, ...]) -> frozenset[str] | None:
        limit: frozenset[str] | None = None
        for subject in subjects:
            policy = self.access.store.get_desktop_policy(subject)
            allowed = policy.get("allowed_desktops") if policy else None
            if allowed is not None:
                if not isinstance(allowed, list):
                    return frozenset()
                values = frozenset(value for value in allowed if isinstance(value, str))
                limit = values if limit is None else limit & values
        return limit

    def observe_catalog_policy(self, principal: DesktopPrincipal) -> DesktopCatalogPolicy:
        """Derive the existing read law's addresses before owner hydration.

        The consumer re-observes current policy before disclosure; this
        observation must not be used as a cached grant for a command.
        """
        with self.access.read_batch():
            subjects = self._subjects(principal)
            if self.access.owner in subjects:
                return DesktopCatalogPolicy(principal.actor, subjects, True, None, ())
            return DesktopCatalogPolicy(principal.actor, subjects, False, self._desktop_limit(subjects),
                                        tuple(self._records(subjects, None, catalog=True)))

    def catalog_scope(self, principal: DesktopPrincipal) -> tuple[str, ...] | None:
        return self.observe_catalog_policy(principal).addresses()

    def allowed(self, principal: DesktopPrincipal, desktop_id: str | None, *, administer: bool = False,
                capability: str | None = None) -> bool:
        with self.access.read_batch():
            return self._allows_subjects(self._subjects(principal), desktop_id, administer=administer, capability=capability)

    def _allows_subjects(self, subjects: tuple[SubjectRef, ...], desktop_id: str | None, *,
                         administer: bool = False, capability: str | None = None) -> bool:
        if self.access.owner in subjects:
            return True
        if capability and not self._allows_subjects(subjects, desktop_id):
            return False
        limit = self._desktop_limit(subjects)
        if limit is not None and (not desktop_id or desktop_id not in limit):
            return False
        return any(_record_permits(record, administer=administer, capability=capability)
                   for record in self._records(subjects, desktop_id))

    def require_navigation(self, principal: DesktopPrincipal, desktop_id: str, *, administer: bool,
                           expected_subjects: tuple[SubjectRef, ...] | None = None) -> DesktopNavigationAccess:
        with self.access.read_batch():
            subjects = self._subjects(principal)
            if (expected_subjects is not None and subjects != expected_subjects) or not self._allows_subjects(
                subjects, desktop_id, administer=administer,
            ):
                raise CallerAccessDenied("desktop_system_access_denied" if administer else "desktop_access_denied")
            return DesktopNavigationAccess(principal, subjects, administer)

    def require(self, principal: DesktopPrincipal | None, desktop_id: str | None, *, administer: bool = False,
                capability: str | None = None) -> None:
        if principal is None or not self.allowed(principal, desktop_id, administer=administer, capability=capability):
            raise CallerAccessDenied("desktop_permission_denied:" + capability if capability else
                                     "desktop_system_access_denied" if administer else "desktop_access_denied")

    def permissions(self, principal: DesktopPrincipal, desktop_id: str) -> dict[str, bool]:
        with self.access.read_batch():
            return {name: self.allowed(principal, desktop_id, capability=name) for name in DESKTOP_PERMISSIONS}

    def session_identity(self, principal: DesktopPrincipal) -> dict[str, Any]:
        """Project the live session's identity; invitation captions grant no role."""
        with self.access.read_batch():
            subjects = self._subjects(principal)
            user = next((subject for subject in subjects if subject.kind == 'user'), None)
            roles = {record.get('role') for record in self._records(subjects, None)}
            role = 'owner' if self.access.owner in subjects else next(
                (value for value in ['co_owner', 'admin', 'member', 'child', 'guest'] if value in roles), 'guest')
            if role == 'guest' and user is None and any(
                (record.get('metadata') or {}).get('desktop_role') == 'member'
                for record in self._records(subjects, None, catalog=True)
            ):
                role = 'member'
            session = self.access.store.get_session(principal.session_id or principal.actor.id) or {}
            return {'subject': (user or principal.actor).to_dict(), 'role': role,
                    'session_id': principal.session_id, 'device_id': session.get('device_id')}

    def set_permissions(self, actor: DesktopPrincipal, desktop_id: str, grant_id: str,
                        permissions: list[str]) -> dict[str, Any]:
        self.require(actor, desktop_id, administer=True)
        selected = set(permissions)
        if selected - DESKTOP_PERMISSIONS.keys():
            raise ValueError("unsupported_desktop_permission")
        with self.access.batch():
            record = self.access.store.get_grant(grant_id)
            if (not record or record.get("scope") != ScopeRef("webspace", desktop_id).to_dict()
                    or not _active(record, time.time())):
                raise CallerAccessDenied("desktop_grant_scope_mismatch")
            capabilities = sorted((set(record.get("capabilities") or ()) - DESKTOP_PERMISSIONS.keys()) | selected)
            result = self.access.store.update_grant(grant_id, {"capabilities": capabilities})
            self.access._audit("desktop.permissions.updated", actor=actor.actor,
                               scope=ScopeRef("webspace", desktop_id),
                               metadata={"grant_id": grant_id, "permissions": sorted(selected)})
            return result

    def require_endpoint_rename(self, principal: DesktopPrincipal, desktop_id: str, endpoint_id: str) -> None:
        self.require(principal, desktop_id, capability="endpoint.rename")
        if self.allowed(principal, desktop_id, administer=True):
            return
        session = self.access.store.get_session(principal.session_id or principal.actor.id) or {}
        if not session.get("device_id") or session["device_id"] != endpoint_id:
            raise CallerAccessDenied("endpoint_owner_required")

    def require_attachment(self, principal: DesktopPrincipal | None, desktop_id: str) -> None:
        self.require(principal, desktop_id)
        from adaos.services.workspaces.index import workspace_exists
        try:
            present = workspace_exists(desktop_id)
        except (sqlite3.Error, OSError) as exc:
            raise PersonalizationAccessError("workspace_catalog_unavailable") from exc
        if not present:
            raise CallerAccessDenied("desktop_access_denied")

    def require_attachment_manifest(self, principal: DesktopPrincipal | None, desktop_id: str) -> WebspaceManifest:
        """Current attachment admission where the consumer needs the same row."""
        self.require(principal, desktop_id)
        from adaos.services.workspaces.index import observe_workspace_manifest
        try:
            manifest = observe_workspace_manifest(desktop_id)
        except (sqlite3.Error, OSError) as exc:
            raise PersonalizationAccessError("workspace_catalog_unavailable") from exc
        if manifest is None:
            raise CallerAccessDenied("desktop_access_denied")
        return manifest

    def is_owner_session(self, principal: DesktopPrincipal | None) -> bool:
        return bool(principal and principal.session_id and self.access.owner in self._subjects(principal))

    def require_owner_session_attachment(self, principal: DesktopPrincipal | None, desktop_id: str) -> None:
        """The bounded sidecar authority may admit only an actual owner session."""
        if not self.is_owner_session(principal):
            raise CallerAccessDenied("owner_desktop_session_required")
        self.require_attachment(principal, desktop_id)

    def require_application_catalog_attachment(self, principal: DesktopPrincipal, desktop_id: str) -> None:
        if principal.session_id:
            self.require_owner_session_attachment(principal, desktop_id)
        elif principal.actor == self.access.owner:
            self.require_attachment(principal, desktop_id)
        else:
            raise CallerAccessDenied("desktop_access_denied")

    def filter_catalog(self, principal: DesktopPrincipal, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return self.observe_catalog_policy(principal).filter_items(items)

    def set_allowed_desktops(self, actor: DesktopPrincipal, subject: SubjectRef,
                             desktops: list[str] | None) -> dict[str, Any]:
        self.require(actor, None, administer=True)
        values = sorted({str(value).strip() for value in desktops if str(value).strip()}) if desktops is not None else None
        return self.access.store.put_desktop_policy(subject, values)

    def share(self, actor: DesktopPrincipal, desktop_id: str, subject: SubjectRef,
              *, expires_at: float | None = None) -> dict[str, Any]:
        self.require(actor, desktop_id, administer=True)
        grant = Grant(grant_id=f"desktop:{desktop_id}:{secrets.token_hex(16)}", subject=subject,
                      scope=ScopeRef("webspace", desktop_id), capabilities=("workspace.read", "workspace.write"),
                      constraints=GrantConstraint(expires_at=expires_at), issued_by=actor.actor)
        with self.access.batch():
            self.access.put_grant(grant, actor=actor.actor)
            return self.access.store.update_grant(grant.grant_id, {"metadata": {"desktop_participation_only": True}})

    def revoke(self, actor: DesktopPrincipal, desktop_id: str, grant_id: str) -> dict[str, Any]:
        self.require(actor, desktop_id, administer=True)
        record = self.access.store.get_grant(grant_id)
        if not record or record.get("scope") != ScopeRef("webspace", desktop_id).to_dict():
            raise CallerAccessDenied("desktop_grant_scope_mismatch")
        return self.access.revoke_grant(grant_id, actor=actor.actor)

    def invite(self, actor: DesktopPrincipal, desktop_id: str, *, ttl_seconds: int = 3600,
               max_sessions: int = 1, role: DesktopInviteRole = "guest",
               session_ttl_seconds: int | None = None) -> dict[str, Any]:
        with self.access.batch():
            self.require(actor, desktop_id, administer=True)
            params = {
                "invite_id": f"desktop-{secrets.token_hex(24)}",
                "scope": ScopeRef("webspace", desktop_id),
                "issued_by": actor.actor,
                "expires_at": time.time() + max(1, min(ttl_seconds, 86400 * 30)),
                "max_sessions": max(1, min(max_sessions, 100)),
            }
            if role == "guest" and session_ttl_seconds is None:
                return self.access.create_guest_join_link(**params)
            return self.access.create_desktop_join_link(
                **params, role=role, session_ttl_seconds=3600 if session_ttl_seconds is None else session_ttl_seconds,
            )

    def issue_credential(self, principal: DesktopPrincipal, *, ttl_seconds: int = 3600,
                         secret: str | None = None) -> dict[str, Any]:
        """Provision only after an ingress has verified an invite claim/session."""
        if not principal.session_id:
            raise CallerAccessDenied("desktop_session_required")
        if secret is not None and re.fullmatch(r'[A-Za-z0-9_-]{43}', secret) is None:
            raise ValueError('invalid browser claim secret')
        with self.access.batch():
            self._subjects(principal)
            now = time.time()
            record = self.access.store.get_session(principal.session_id) or {}
            expires_at = min(now + max(1, min(ttl_seconds, MAX_DESKTOP_SESSION_SECONDS)),
                             float(record.get("expires_at") or now + ttl_seconds))
            token = f"{_CREDENTIAL_PREFIX}{principal.session_id}.{secret or secrets.token_urlsafe(32)}"
            self.access.store.update_session(principal.session_id, {"desktop_credential": {
                "token_hash": hashlib.sha256(token.encode()).hexdigest(), "expires_at": expires_at,
            }})
        return {"access_token": token, "token_type": "Bearer", "expires_at": expires_at}

    def authenticate(self, token: str) -> DesktopPrincipal:
        if not token.startswith(_CREDENTIAL_PREFIX) or len(token) > 1024:
            raise CallerAccessDenied("desktop_credential_invalid")
        session_id, separator, secret = token[len(_CREDENTIAL_PREFIX):].rpartition(".")
        if not separator or not session_id or len(secret) != 43:
            raise CallerAccessDenied("desktop_credential_invalid")
        principal = DesktopPrincipal(SubjectRef("session", session_id), session_id)
        with self.access.read_batch():
            self._subjects(principal)
            credential = (self.access.store.get_session(session_id) or {}).get("desktop_credential") or {}
            try:
                expiry = float(credential.get("expires_at") or 0)
            except (ValueError, TypeError) as exc:
                raise CallerAccessDenied("desktop_credential_invalid") from exc
            if not math.isfinite(expiry) or expiry <= time.time() or not hmac.compare_digest(
                    str(credential.get("token_hash") or ""), hashlib.sha256(token.encode()).hexdigest()):
                raise CallerAccessDenied("desktop_credential_invalid")
        return DesktopPrincipal(principal.actor, principal.session_id, expiry)


@dataclass(frozen=True)
class _DesktopAccessCheck:
    principal: DesktopPrincipal
    desktop_id: str | None
    administer: bool


def _check_desktop_access_batch(checks: tuple[_DesktopAccessCheck, ...], *,
                                require_existing: bool = True) -> dict[_DesktopAccessCheck, Exception | None]:
    """One current committed policy generation and, for leases, one catalog read.

    No cached allow result escapes a batch. A request arriving after dispatch
    is never attached to the earlier observation, even for the same subject.
    """
    started = phase_started = time.perf_counter()
    phase = "service_resolution"
    phases: dict[str, float] = {}
    completed = False

    def advance(next_phase: str) -> None:
        nonlocal phase, phase_started
        now = time.perf_counter()
        phases[phase] = round((now - phase_started) * 1000, 3)
        phase, phase_started = next_phase, now

    try:
        service = DesktopAccessService()
        result: dict[_DesktopAccessCheck, Exception | None] = {}
        advance("policy_snapshot")
        with service.access.read_batch():
            advance("policy_checks")
            for check in checks:
                try:
                    service.require(check.principal, check.desktop_id,
                                    administer=check.administer if check.desktop_id is None else False)
                    result[check] = None
                except PersonalizationAccessError:
                    raise
                except (PermissionError, ValueError, RuntimeError) as exc:
                    result[check] = exc
            advance("policy_exit")
        advance("workspace_prepare")
        desktops = {check.desktop_id for check, error in result.items()
                    if error is None and check.desktop_id is not None}
        if desktops and require_existing:
            from adaos.services.workspaces.index import existing_workspace_ids

            advance("workspace_existence")
            try:
                existing = existing_workspace_ids(desktops)
            except (sqlite3.Error, OSError) as exc:
                raise PersonalizationAccessError("workspace_catalog_unavailable") from exc
            advance("workspace_result")
            for check, error in result.items():
                if error is None and check.desktop_id is not None and check.desktop_id not in existing:
                    result[check] = CallerAccessDenied("desktop_access_denied")
        completed = True
        return result
    finally:
        # The outer coordinator already measures queue and result delivery.
        # Attribute long *native* execution to the same existing owner reads,
        # including a failed stage, without another observation or any inputs.
        finished = time.perf_counter()
        elapsed_ms = (finished - started) * 1000
        if elapsed_ms >= 250 or not completed:
            phases[phase] = round((finished - phase_started) * 1000, 3)
            logging.getLogger(__name__).info(
                "Desktop native access observation checks=%d require_existing=%s "
                "elapsed_ms=%.3f incomplete_phase=%s phases_ms=%s",
                len(checks), require_existing, elapsed_ms, None if completed else phase, phases,
            )


def _check_desktop_frame_access_batch(checks: tuple[_DesktopAccessCheck, ...]) -> dict[_DesktopAccessCheck, Exception | None]:
    # Preserve the existing per-frame require() contract. The attachment
    # lease's separate revocation observation also checks room existence.
    return _check_desktop_access_batch(checks, require_existing=False)


@dataclass(slots=True)
class _DesktopAccessBatchObservation:
    stamps: dict[str, float]
    capture_decision: bool = False
    decision: tuple[float, dict[_DesktopAccessCheck, Exception | None]] | None = None


@dataclass(slots=True)
class _DesktopAccessObservationTiming:
    enqueued_at: float = 0.0
    native: _DesktopAccessBatchObservation | None = None
    result_at: float | None = None

    def offsets_ms(self, started: float) -> dict[str, float]:
        marks = {"enqueued": self.enqueued_at, **(self.native.stamps if self.native else {})}
        if self.result_at is not None:
            marks["result_delivered"] = self.result_at
        return {name: round((at - started) * 1000, 3) for name, at in marks.items() if at}


class _DesktopAccessObservationCoordinator:
    """Loop-owned bounded batching with independent waiter deadlines.

    One native observation at a time; later requests wait for a separate
    current cut. Canceled waiters are dropped before native submission.
    """
    _MAX_CHECKS = 64
    _MAX_WAITERS = 256
    _COALESCE_SECONDS = 0.0
    _PRESSURE_REASON = "desktop_access_pending"
    _WORKER_NAME = "desktop-access-observation"

    def __init__(self) -> None:
        self.pending: dict[_DesktopAccessCheck, list[asyncio.Future]] = {}
        self.worker: asyncio.Task | None = None
        self.waiter_count = 0
        self._waiter_times: dict[asyncio.Future, list[float | None]] = {}
        self._timed_waiters: dict[asyncio.Future, _DesktopAccessObservationTiming] = {}

    async def observe(self, check: _DesktopAccessCheck, timing: _DesktopAccessObservationTiming | None = None) -> None:
        from adaos.services.runtime_executor import BrowserControlBusy

        if (self.waiter_count >= self._MAX_WAITERS
                or (check not in self.pending and len(self.pending) >= self._MAX_CHECKS)):
            raise BrowserControlBusy(self._PRESSURE_REASON)
        future = asyncio.get_running_loop().create_future()
        self.pending.setdefault(check, []).append(future)
        enqueued = time.perf_counter()
        self._waiter_times[future] = [enqueued, None]
        if timing is not None:
            timing.enqueued_at = enqueued
            self._timed_waiters[future] = timing
        self.waiter_count += 1
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain(), name=self._WORKER_NAME)
        try:
            await future
        finally:
            self.waiter_count -= 1
            self._timed_waiters.pop(future, None)
            observed = self._waiter_times.pop(future, None)
            if observed is not None and observed[1] is not None:
                now = time.perf_counter()
                self._record_waiter(
                    elapsed_ms=(now - observed[0]) * 1000,
                    resume_ms=(now - observed[1]) * 1000,
                )
            # A native worker can remain occupied beyond all waiter
            # deadlines. Bound the actual queue, not just live waiters.
            queued = self.pending.get(check)
            if queued is not None and future in queued:
                queued.remove(future)
                if not queued:
                    self.pending.pop(check, None)

    async def _observe_native(self, checks: tuple[_DesktopAccessCheck, ...], observation: _DesktopAccessBatchObservation):
        raise NotImplementedError

    def _record_batch(self, *, checks: int, waiters: int, elapsed_ms: float, failed: bool,
                      cancelled: int, phases: Mapping[str, float]) -> None:
        pass

    def _record_waiter(self, *, elapsed_ms: float, resume_ms: float) -> None:
        pass

    async def _drain(self) -> None:
        try:
            while self.pending:
                if self._COALESCE_SECONDS:
                    first_enqueued = min(self._waiter_times[future][0]
                                         for futures in self.pending.values() for future in futures)
                    remaining = first_enqueued + self._COALESCE_SECONDS - time.perf_counter()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                else:
                    await asyncio.sleep(0)
                pending, self.pending = self.pending, {}
                # Never submit work for callers that have already timed out.
                batch = {check: [future for future in futures if not future.done()]
                         for check, futures in pending.items()}
                batch = {check: futures for check, futures in batch.items() if futures}
                if not batch:
                    continue
                started = time.perf_counter()
                oldest = min(self._waiter_times[future][0] for futures in batch.values() for future in futures)
                stamps = {"dispatched": started}
                timed = [self._timed_waiters[future] for futures in batch.values() for future in futures
                         if future in self._timed_waiters] if self._timed_waiters else []
                observation = _DesktopAccessBatchObservation(stamps, capture_decision=bool(timed))
                for timing in timed:
                    timing.native = observation
                failed = False
                try:
                    results = await self._observe_native(tuple(batch), observation)
                except asyncio.CancelledError:
                    for futures in batch.values():
                        for future in futures:
                            future.cancel()
                    raise
                except Exception as exc:
                    failed = True
                    results = dict.fromkeys(batch, exc)
                if not isinstance(results, dict):
                    failed = True
                    results = dict.fromkeys(batch, RuntimeError("desktop_revocation_observation_invalid"))
                delivered = time.perf_counter()
                for timing in timed:
                    timing.result_at = delivered
                phases = {
                    "enqueue_to_dispatch_max_ms": round((started - oldest) * 1000, 3),
                    "enqueue_to_delivery_max_ms": round((delivered - oldest) * 1000, 3),
                }
                for name, left, right in (
                    ("dispatch_to_submit_ms", None, "submitted"),
                    ("native_queue_ms", "submitted", "native_started"),
                    ("native_execution_ms", "native_started", "native_finished"),
                    ("completion_delivery_ms", "native_finished", None),
                ):
                    a = started if left is None else stamps.get(left)
                    b = delivered if right is None else stamps.get(right)
                    if a is not None and b is not None:
                        phases[name] = round((b - a) * 1000, 3)
                cancelled = sum(future.cancelled() for futures in batch.values() for future in futures)
                for check, futures in batch.items():
                    error = results.get(check, RuntimeError("desktop_revocation_observation_missing"))
                    for future in futures:
                        if future.done():
                            continue
                        self._waiter_times[future][1] = time.perf_counter()
                        if error is None:
                            future.set_result(None)
                        else:
                            future.set_exception(error)
                self._record_batch(
                    checks=len(batch), waiters=sum(map(len, batch.values())),
                    elapsed_ms=(delivered - started) * 1000, failed=failed,
                    cancelled=cancelled, phases=phases,
                )
        finally:
            for futures in self.pending.values():
                for future in futures:
                    future.cancel()
            self.pending.clear()
            self.worker = None


async def _timed_desktop_access_batch(lane, checker, checks, observation):
    """Separate native execution from dispatch and loop delivery; no grant cache."""
    stamps = observation.stamps

    @wraps(checker)
    def measured(values):
        stamps["native_started"] = time.perf_counter()
        try:
            result = checker(values)
            if observation.capture_decision and isinstance(result, dict):
                observation.decision = (time.monotonic(), result)
            return result
        finally:
            stamps["native_finished"] = time.perf_counter()

    stamps["submitted"] = time.perf_counter()
    return await lane(measured, checks)


class _DesktopRevocationCoordinator(_DesktopAccessObservationCoordinator):
    """The existing separate reserve for idle attachment/expiry observations."""

    _COALESCE_SECONDS = 0.01
    _PRESSURE_REASON = "desktop_revocation_pending"
    _WORKER_NAME = "desktop-revocation-observation"

    async def _observe_native(self, checks: tuple[_DesktopAccessCheck, ...], observation: _DesktopAccessBatchObservation):
        from adaos.services.runtime_executor import run_runtime_revocation_control
        return await _timed_desktop_access_batch(run_runtime_revocation_control, _check_desktop_access_batch, checks, observation)

    def _record_batch(self, *, checks: int, waiters: int, elapsed_ms: float, failed: bool,
                      cancelled: int, phases: Mapping[str, float]) -> None:
        if phases["enqueue_to_delivery_max_ms"] >= 250 or failed or cancelled:
            logging.getLogger(__name__).info(
                "Desktop revocation observation checks=%d waiters=%d cancelled=%d elapsed_ms=%.3f failed=%s phases_ms=%s",
                checks, waiters, cancelled, elapsed_ms, failed, phases,
            )

    def _record_waiter(self, *, elapsed_ms: float, resume_ms: float) -> None:
        if resume_ms >= 250:
            logging.getLogger(__name__).info(
                "Desktop revocation waiter delivery elapsed_ms=%.3f resume_ms=%.3f", elapsed_ms, resume_ms,
            )


class _DesktopFrameAccessCoordinator(_DesktopAccessObservationCoordinator):
    """Share a fresh admission observation for frames already awaiting it.

    A burst of Yjs updates must not fill the native control executor with
    identical policy reads. Use the existing admitted-control lane, not the
    first-attachment or idle-revocation reserve. Nothing arriving after the
    dispatch joins that decision, and no allow result survives a batch.
    """

    _COALESCE_SECONDS = 0.0  # only the next loop turn, not an additional lease
    _PRESSURE_REASON = "desktop_frame_access_pending"
    _WORKER_NAME = "desktop-frame-access-observation"

    async def _observe_native(self, checks: tuple[_DesktopAccessCheck, ...], observation: _DesktopAccessBatchObservation):
        from adaos.services.runtime_executor import run_runtime_browser_control
        return await _timed_desktop_access_batch(run_runtime_browser_control, _check_desktop_frame_access_batch, checks, observation)

    def _record_batch(self, *, checks: int, waiters: int, elapsed_ms: float, failed: bool,
                      cancelled: int, phases: Mapping[str, float]) -> None:
        if waiters >= 8 or elapsed_ms >= 250 or failed:
            logging.getLogger(__name__).info(
                "Desktop frame access observation checks=%d waiters=%d elapsed_ms=%.3f failed=%s phases_ms=%s",
                checks, waiters, elapsed_ms, failed, phases,
            )


async def observe_desktop_frame_access(principal: DesktopPrincipal, desktop_id: str) -> None:
    """Bounded current admission of one received/sent frame; no cached grant."""
    from adaos.services.agent_context import get_ctx
    from adaos.services.runtime_executor import BrowserControlBusy

    loop = asyncio.get_running_loop()
    coordinators = getattr(loop, "_adaos_desktop_frame_access", None)
    if coordinators is None:
        coordinators = {}
        setattr(loop, "_adaos_desktop_frame_access", coordinators)
    # Native reads run in the dispatcher's captured context. Never join
    # callers from a different AgentContext into the same policy observation.
    context = get_ctx()
    key = id(context)
    for prior_key, prior in tuple(coordinators.items()):
        if prior.worker is None and not prior.waiter_count:
            coordinators.pop(prior_key, None)
    coordinator = coordinators.get(key)
    if coordinator is None:
        if len(coordinators) >= 16:
            raise BrowserControlBusy("desktop_frame_context_pending")
        coordinator = _DesktopFrameAccessCoordinator()
        coordinators[key] = coordinator
    try:
        await coordinator.observe(_DesktopAccessCheck(principal, desktop_id, False))
    finally:
        if coordinator.worker is None and not coordinator.waiter_count and coordinators.get(key) is coordinator:
            coordinators.pop(key, None)


async def observe_desktop_access(principal: DesktopPrincipal, desktop_id: str | None,
                                 *, administer: bool = False, timing: _DesktopAccessObservationTiming | None = None) -> None:
    loop = asyncio.get_running_loop()
    coordinator = getattr(loop, "_adaos_desktop_revocation", None)
    if coordinator is None:
        coordinator = _DesktopRevocationCoordinator()
        setattr(loop, "_adaos_desktop_revocation", coordinator)
    await coordinator.observe(_DesktopAccessCheck(principal, desktop_id, administer), timing)


_DESKTOP_ACCESS_OBSERVATION_SECONDS = 2.0
_DESKTOP_ACCESS_PAUSE_SECONDS = 2 * _DESKTOP_ACCESS_OBSERVATION_SECONDS


async def _watch_desktop_access_once(principal: DesktopPrincipal, desktop_id: str | None, *,
                                     administer: bool, deadline: float,
                                     timing: _DesktopAccessObservationTiming | None) -> bool:
    """Return whether the idle watcher used a timely decision pending delivery."""
    try:
        async with asyncio.timeout_at(deadline):
            await observe_desktop_access(principal, desktop_id, administer=administer, timing=timing)
        return False
    except asyncio.TimeoutError:
        decision = timing.native.decision if timing and timing.native else None
        if decision is None:
            raise
        checked_at, results = decision
        check = _DesktopAccessCheck(principal, desktop_id, administer)
        age = asyncio.get_running_loop().time() - checked_at
        if checked_at > deadline or not 0 <= age <= _DESKTOP_ACCESS_OBSERVATION_SECONDS or check not in results:
            raise
        error = results[check]
        if error is not None:
            raise error
        # This keeps only the carrier. Each frame still needs its own
        # current policy check, and the next idle observation starts now.
        return True


async def watch_desktop_access(principal: DesktopPrincipal, desktop_id: str | None, close,
                               *, administer: bool = False, close_busy=None,
                               yws_attempt_id: str | None = None, client_attempt_id: str | None = None,
                               access_ready: asyncio.Event | None = None) -> None:
    """Expire idle attachments as well as checking access on every data frame."""
    from adaos.services.runtime_executor import BrowserControlBusy

    loop = asyncio.get_running_loop()
    log = logging.getLogger(__name__)
    recheck_now = False
    paused_until: float | None = None
    while True:
        if not recheck_now:
            await asyncio.sleep(1)
        recheck_now = False
        # Transient admission failures can occur before the observation has
        # spent its budget. Retry within the existing two-second deadline;
        # never extend the lease, cache permission, or delay an explicit
        # revocation. The coordinator coalesces concurrent observers.
        started = loop.time()
        started_counter = time.perf_counter()
        started_cpu = time.thread_time() if yws_attempt_id else 0.0
        deadline = started + _DESKTOP_ACCESS_OBSERVATION_SECONDS
        if paused_until is not None:
            deadline = min(deadline, paused_until)
        attempts = 0
        last_failure = "observation_timeout"
        checked = False
        timing = None
        while loop.time() < deadline:
            attempts += 1
            timing = _DesktopAccessObservationTiming() if yws_attempt_id else None
            try:
                # Queue the observation on this turn of the owner loop.
                recheck_now = await _watch_desktop_access_once(
                    principal, desktop_id, administer=administer, deadline=deadline, timing=timing,
                )
                if recheck_now and timing is not None:
                    log.info(
                        "yws retained after timely access observation pending delivery webspace=%s runtime=%s "
                        "attempt=%s client_attempt=%s offsets_ms=%s",
                        desktop_id, runtime_instance_id(), yws_attempt_id, client_attempt_id,
                        timing.offsets_ms(started_counter),
                    )
                checked = True
                break
            except (BrowserControlBusy, PersonalizationAccessError) as exc:
                last_failure = type(exc).__name__
                remaining = deadline - loop.time()
                if remaining <= 0:
                    continue
                await asyncio.sleep(min(0.2, remaining))
            except asyncio.TimeoutError:
                # A timed-out observation spends the shared budget.
                last_failure = "observation_timeout"
                break
            except (PermissionError, ValueError, RuntimeError):
                await close()
                return
            except Exception:
                # An unexpected failure is not proof of permission.
                log.warning("desktop access observation failed type=unexpected attempts=%d", attempts)
                await (close_busy or close)()
                return
        if checked:
            paused_until = None
            if access_ready is not None and not access_ready.is_set():
                access_ready.set()
                log.info("yws frames resumed after fresh access observation webspace=%s runtime=%s attempt=%s client_attempt=%s",
                         desktop_id, runtime_instance_id(), yws_attempt_id, client_attempt_id)
        else:
            finished = loop.time()
            log.warning(
                "desktop access observation deadline exhausted reason=%s attempts=%d webspace=%s elapsed_ms=%.3f overrun_ms=%.3f",
                last_failure, attempts, desktop_id, (finished - started) * 1000, max(0.0, finished - deadline) * 1000,
            )
            if access_ready is not None and access_ready.is_set():
                # Bound how long the carrier can wait with its data path closed.
                access_ready.clear()
                paused_until = finished + _DESKTOP_ACCESS_PAUSE_SECONDS
                log.info("yws frames paused pending fresh access observation webspace=%s runtime=%s attempt=%s client_attempt=%s",
                         desktop_id, runtime_instance_id(), yws_attempt_id, client_attempt_id)
            if paused_until is not None and finished < paused_until:
                recheck_now = True
                continue
            if yws_attempt_id:
                log.info(
                    "yws access observation expired webspace=%s runtime=%s attempt=%s client_attempt=%s "
                    "reason=%s owner_thread=%d owner_cpu_ms=%.3f offsets_ms=%s",
                    desktop_id, runtime_instance_id(), yws_attempt_id, client_attempt_id, last_failure,
                    threading.get_native_id(), (time.thread_time() - started_cpu) * 1000,
                    timing.offsets_ms(started_counter) if timing is not None else {},
                )
            await (close_busy or close)()
            return


def require_sdk_desktop(desktop_id: str | None, *, administer: bool = False,
                        capability: str | None = None) -> DesktopPrincipal:
    """SDK/MCP invocations must carry Core-bound caller context."""
    from adaos.services.policy.caller import current_caller
    actor = current_caller()
    if actor is None:
        raise CallerAccessDenied("desktop_verified_caller_required")
    principal = DesktopPrincipal(actor, actor.id if actor.kind == "session" else None)
    DesktopAccessService().require(principal, desktop_id, administer=administer, capability=capability)
    return principal


def authorize_desktop_change(desktop_id: str, capability: str | None = None) -> None:
    """Internal projections are trusted; browser/SDK mutations retain their caller."""
    from adaos.services.policy.caller import current_caller
    if current_caller() is not None:
        require_sdk_desktop(desktop_id, administer=capability is None, capability=capability)


def resolve_sdk_desktop(desktop_id: str | None = None) -> str:
    """Resolve omitted SDK addresses from the invocation, never device focus."""
    from adaos.services.policy.caller import current_caller, current_caller_scope
    from adaos.services.policy.invocation import current_invocation
    from adaos.services.yjs.webspace import coerce_webspace_id
    invocation = current_invocation() or {}
    scope = current_caller_scope()
    target = coerce_webspace_id(desktop_id or invocation.get("webspace_id") or
        (scope.id if scope is not None and scope.kind == "webspace" else None))
    if current_caller() is not None:
        require_sdk_desktop(target)
    return target


def _desktop_topic_target(kind: str) -> str | None:
    if kind.startswith(_DESKTOP_DATA_TOPICS):
        parts = kind.split(".", 3)
        if len(parts) > 3:
            return parts[2] or None
    return None


def desktop_event_allowed(principal: DesktopPrincipal | None, message: Mapping[str, Any]) -> bool:
    """Global administrative events cannot leak through wildcard subscriptions."""
    if principal is None:
        return False
    payload = message.get("payload") or {}
    meta = payload.get("_meta") if isinstance(payload, Mapping) else {}
    meta = meta if isinstance(meta, Mapping) else {}
    target = str(payload.get("webspace_id") or meta.get("webspace_id") or "") if isinstance(payload, Mapping) else ""
    kind = str(message.get("kind") or message.get("type") or "")
    topic_target = _desktop_topic_target(kind)
    target = target or topic_target
    try:
        policy = DesktopAccessService()
        if kind == APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC:
            subject_ref = payload.get("subject_ref") if isinstance(payload, Mapping) else None
            with policy.access.read_batch():
                return any(subject.ref() == subject_ref for subject in policy._subjects(principal))
        webspace_id = payload.get("webspace_id") if isinstance(payload, Mapping) else None
        if kind in WORKSPACE_APPLICATION_LAUNCHER_TOPICS or (kind == APPLICATION_DASHBOARD_CHANGED_TOPIC and webspace_id is not None):
            if not isinstance(webspace_id, str) or not webspace_id.strip():
                return False
            if kind == WORKSPACE_APPLICATION_LAYOUT_CHANGED_TOPIC:
                # Home participants receive only a room-scoped wake. The
                # subsequent launcher read applies the individual grants.
                policy.require_attachment(principal, webspace_id)
            else:
                policy.require_application_catalog_attachment(principal, webspace_id)
            return True
        if kind in (APPLICATION_DASHBOARD_CHANGED_TOPIC, APPLICATION_ACCESS_CHANGED_TOPIC) or kind in APPLICATION_CATALOG_CHANGED_TOPICS.values():
            with policy.access.read_batch():
                subject, _ = policy.invocation_subject(principal)
            return subject == policy.access.owner
        return policy.allowed(principal, target or None, administer=not bool(target)) and (
            not topic_target or topic_target == target or policy.allowed(principal, topic_target))
    except (PermissionError, ValueError, RuntimeError):
        return False


def desktop_event_message(principal: DesktopPrincipal | None, message: dict[str, Any]) -> dict[str, Any] | None:
    if not desktop_event_allowed(principal, message):
        return None
    kind = message.get("kind") or message.get("type")
    if kind in WORKSPACE_APPLICATION_LAUNCHER_TOPICS:
        return {**message, "payload": {"webspace_id": message["payload"]["webspace_id"]}}
    if kind in (APPLICATION_DASHBOARD_CHANGED_TOPIC, APPLICATION_ACCESS_CHANGED_TOPIC):
        payload = message.get("payload")
        allowed = ("application_id", "webspace_id") if kind == APPLICATION_DASHBOARD_CHANGED_TOPIC else ("application_id",)
        return {**message, "payload": {key: payload[key] for key in allowed
                                        if isinstance(payload, Mapping) and isinstance(payload.get(key), str)}}
    if kind == APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC or kind in APPLICATION_CATALOG_CHANGED_TOPICS.values():
        return {**message, "payload": {}}
    return message


def filter_desktop_topics(principal: DesktopPrincipal | None, raw_topics: Any) -> list[str]:
    if not isinstance(raw_topics, list):
        return []
    approved = []
    decisions: dict[str | None, bool] = {}
    for raw_topic in raw_topics[:128]:
        topic = str(raw_topic)
        if topic.startswith(_DESKTOP_DATA_TOPICS):
            target = _desktop_topic_target(topic)
            if target not in decisions:
                decisions[target] = desktop_event_allowed(principal, {"kind": topic})
            if not decisions[target]:
                continue
        approved.append(topic)
    return approved


def require_desktop_command(kind: str, payload: Mapping[str, Any], desktop_id: str,
                            principal: DesktopPrincipal | None) -> None:
    """Called by every transport before dispatch; payload roles/actors are ignored."""
    if not isinstance(kind, str) or not isinstance(payload, Mapping):
        raise CallerAccessDenied("invalid_desktop_command")
    # Resolve the same authority once for this command and verify its aliases
    # against one committed snapshot. Multiple commands/frames still observe
    # current facts independently; there is no reusable access decision.
    service = DesktopAccessService()
    attachment_targets: list[str] = []
    with service.access.read_batch():
        _require_desktop_command(service, kind, payload, desktop_id, principal, attachment_targets)
    # Workspace lookup has its own storage/lock hierarchy. Do not hold the
    # access-facts transaction over it. Recheck the actual attachment after
    # all command scopes have passed.
    for target in attachment_targets:
        service.require_attachment(principal, target)


def _require_desktop_command(service: DesktopAccessService, kind: str, payload: Mapping[str, Any],
                             desktop_id: str, principal: DesktopPrincipal | None,
                             attachment_targets: list[str]) -> None:
    if kind == "skill.event.publish":
        event = str(payload.get("event_type") or payload.get("type") or "")
        nested = payload.get("payload") or {}
        if not isinstance(nested, Mapping) or event == "skill.event.publish":
            raise CallerAccessDenied("invalid_desktop_command")
        _require_desktop_command(service, event, {**nested, "webspace_id": nested.get("webspace_id") or payload.get("webspace_id")}, desktop_id, principal, attachment_targets)
    if kind.startswith(("skills.", "nlp.teacher.", "sys.", "core.", "node.", "personalization.", "access.")):
        service.require(principal, None, administer=True)
    target = str(payload.get("webspace_id") or payload.get("workspace_id") or
                 (payload.get("id") if kind.startswith("desktop.webspace.") else None) or desktop_id).strip()
    administrative = kind in ADMIN_COMMANDS or (
        kind in {"desktop.scenario.set", "desktop.webspace.use", "desktop.webspace.go_home"}
        and bool(payload.get("set_home") or payload.get("persist_home") or payload.get("recreate_room")))
    delegated = None
    if kind == "desktop.webspace.rename" or (kind == "desktop.webspace.update" and set(payload) <= {
            "webspace_id", "workspace_id", "id", "title", "request_id", "_meta"}):
        delegated = "desktop.rename"
        administrative = False
    if kind.startswith("desktop.webspace.") and kind not in {
            "desktop.webspace.use", "desktop.webspace.go_home", "desktop.webspace.list", "desktop.webspace.describe"} and not delegated:
        administrative = True
    service.require(principal, None if kind == "desktop.webspace.create" else target,
                    administer=administrative, capability=delegated)
    if kind == "device.register":
        # Registration is presence, never permission to resurrect a deleted
        # desktop while an old invitation/grant still exists.
        attachment_targets.append(target)
    if kind != "desktop.webspace.create":
        for alternate in [payload.get("workspace_id"),
                          payload.get("id") if kind.startswith("desktop.webspace.") else None]:
            if alternate:
                service.require(principal, str(alternate), administer=administrative, capability=delegated)
    meta = payload.get("_meta") or {}
    if isinstance(meta, Mapping) and meta.get("webspace_id"):
        service.require(principal, str(meta["webspace_id"]), administer=administrative, capability=delegated)
