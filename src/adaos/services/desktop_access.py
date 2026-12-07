"""Desktop admission and system rights, independent of Application UI roles."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import hashlib
import hmac
import math
import re
import secrets
import time
from typing import Any, Iterable, Mapping

from adaos.domain.personalization_access import Grant, GrantConstraint, ScopeRef, SubjectRef
from adaos.services.personalization_access import PersonalizationAccessService
from adaos.services.policy.caller import CallerAccessDenied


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

    def _records(self, subjects: tuple[SubjectRef, ...], desktop_id: str | None):
        keys = {subject.ref() for subject in subjects}
        for original in [*self.access.store.iter_grants(), *self.access.store.iter_memberships()]:
            record = dict(original)
            linked_id = str(record.get("grant_id") or "")
            if linked_id.startswith("membership:"):
                linked = self.access.store.get_grant(linked_id[len("membership:"):])
                if not linked or not _active(linked, time.time()):
                    continue
                record["metadata"] = linked.get("metadata") or {}
                record["capabilities"] = linked.get("capabilities") or []
            subject = record.get("subject") or {}
            if f"{subject.get('kind')}:{subject.get('id')}" not in keys or not _active(record, time.time()):
                continue
            scope = record.get("scope") or {}
            if scope.get("kind") == "subnet":
                from adaos.services.personalization_runtime import current_subnet_id
                # A grant for another subnet must never become a wildcard.
                if scope.get("id") != (self.subnet_id or current_subnet_id()):
                    continue
            elif not (desktop_id and scope.get("kind") == "webspace" and scope.get("id") == desktop_id):
                continue
            allowed_scopes = (record.get("constraints") or {}).get("allowed_scopes") or []
            if allowed_scopes and {"kind": "webspace", "id": desktop_id} not in allowed_scopes:
                continue
            metadata = record.get("metadata") or {}
            invite_id = metadata.get("invite_id")
            if invite_id:
                invite = self.access.store.get_invite(invite_id)
                if not invite or invite.get("status") in {"revoked", "expired"}:
                    continue
                if (invite.get("scope") or {}).get("kind") == "webspace":
                    record["metadata"] = {**metadata, "desktop_participation_only": True}
            yield record

    def allowed(self, principal: DesktopPrincipal, desktop_id: str | None, *, administer: bool = False,
                capability: str | None = None) -> bool:
        with self.access.read_batch():
            subjects = self._subjects(principal)
            if self.access.owner in subjects:
                return True
            if capability and not self.allowed(principal, desktop_id):
                return False
            for subject in subjects:
                limit = self.access.store.get_desktop_policy(subject)
                if limit and limit.get("allowed_desktops") is not None:
                    if not desktop_id or desktop_id not in limit["allowed_desktops"]:
                        return False
            for record in self._records(subjects, desktop_id):
                role = record.get("role")
                # A sharing invite never confers system administration, even
                # if its historical preset has a privileged display name.
                shared = (record.get("metadata") or {}).get("desktop_participation_only")
                if capability:
                    if (role in ADMIN_ROLES and not shared) or capability in (record.get("capabilities") or ()):
                        return True
                elif administer:
                    if role in ADMIN_ROLES and not shared:
                        return True
                elif role or "workspace.read" in (record.get("capabilities") or ()):
                    return True
            return False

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
        from adaos.services.workspaces.index import get_workspace
        if get_workspace(desktop_id) is None:
            raise CallerAccessDenied("desktop_access_denied")

    def require_owner_session_attachment(self, principal: DesktopPrincipal | None, desktop_id: str) -> None:
        """The bounded sidecar authority may admit only an actual owner session."""
        if principal is None or not principal.session_id or self.access.owner not in self._subjects(principal):
            raise CallerAccessDenied("owner_desktop_session_required")
        self.require_attachment(principal, desktop_id)

    def filter_catalog(self, principal: DesktopPrincipal, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        with self.access.read_batch():
            result = []
            subjects = self._subjects(principal)
            personalization_scope = next((subject.ref() for subject in subjects if subject.kind == 'user'), principal.actor.ref())
            for item in items:
                target = str(item.get("id") or item.get("webspace_id") or "")
                if self.allowed(principal, target):
                    result.append({**item, "can_administer": self.allowed(principal, target, administer=True),
                                   "permissions": self.permissions(principal, target),
                                   "personalization_scope": personalization_scope})
            return result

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
               max_sessions: int = 1) -> dict[str, Any]:
        self.require(actor, desktop_id, administer=True)
        return self.access.create_guest_join_link(
            invite_id=f"desktop-{secrets.token_hex(24)}", scope=ScopeRef("webspace", desktop_id),
            issued_by=actor.actor, expires_at=time.time() + max(1, min(ttl_seconds, 86400 * 30)),
            max_sessions=max(1, min(max_sessions, 100)))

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
            expires_at = min(now + max(1, min(ttl_seconds, 86400)), float(record.get("expires_at") or now + ttl_seconds))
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


async def watch_desktop_access(principal: DesktopPrincipal, desktop_id: str | None, close,
                               *, administer: bool = False, close_busy=None) -> None:
    """Expire idle attachments as well as checking access on every data frame."""
    from adaos.services.runtime_executor import BrowserControlBusy, run_runtime_revocation_control
    from adaos.services.personalization_access import PersonalizationAccessError

    while True:
        await asyncio.sleep(1)
        try:
            def check():
                if desktop_id is None:
                    DesktopAccessService().require(principal, None, administer=administer)
                else:
                    DesktopAccessService().require_attachment(principal, desktop_id)

            await asyncio.wait_for(run_runtime_revocation_control(check), timeout=2.0)
        except (BrowserControlBusy, asyncio.TimeoutError, PersonalizationAccessError):
            # Do not keep a potentially revoked attachment alive indefinitely
            # behind a busy policy store, or misreport overload as a denial.
            await (close_busy or close)()
            return
        except (PermissionError, ValueError, RuntimeError):
            await close()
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
        return policy.allowed(principal, target or None, administer=not bool(target)) and (
            not topic_target or topic_target == target or policy.allowed(principal, topic_target))
    except (PermissionError, ValueError, RuntimeError):
        return False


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
