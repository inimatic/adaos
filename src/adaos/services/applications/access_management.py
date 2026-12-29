from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
import time
from typing import Any, Iterable, Mapping, Sequence

from adaos.domain.application import ApplicationRelease, SelectedRuntimeEdition, utc_now
from adaos.sdk.core.decorators import subscribe
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.domain.application_access import (
    ApplicationAccessGrant,
    ApplicationPermissionProfile,
    ApplicationVerificationReport,
    VerificationCheck,
    access_profile_update_requires_review,
    build_application_verification_report,
    canonical_payload_digest,
    classify_access_profile_diff,
    evaluate_application_access,
    is_high_risk_permission,
    resource_consent_roles,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock

from .access import (
    ApplicationAccessError,
    ApplicationAccessService,
    application_consent_source_is_current,
    resource_consent_can_narrow_grant,
)
from .service import ApplicationService
from .store import ApplicationStoreError, ReleaseAccessDeclarations, _read
from .read_observation import observe_read, read_phase


_log = logging.getLogger("adaos.applications.access")
_RUNTIME_CONTEXT_CACHE_LOCK = RLock()
_RUNTIME_CONTEXT_KEY_LOCKS: dict[tuple[str, str, str, str, str, str], RLock] = {}
_RUNTIME_CONTEXT_CACHE: dict[
    tuple[str, str, str, str, str, str],
    tuple[tuple[tuple[str, int, int], ...], dict[str, Any] | None],
] = {}


def _folder_read_preference(profile: ApplicationPermissionProfile, grant: ApplicationAccessGrant, permission: str) -> bool:
    return (permission == "workspace.read" and profile.defers_optional_permission(permission)
            and resource_consent_can_narrow_grant(grant, None))


def _runtime_authority_signature(
    root: Path,
    *,
    application_id: str = "",
    release_digest: str = "",
    webspace_id: str = "",
) -> tuple[tuple[str, int, int], ...]:
    """Cheap, cross-process invalidation for the runtime authority projection."""

    def identity(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def append(path: Path) -> None:
        try:
            stat = path.stat()
        except OSError:
            values.append((path.relative_to(root).as_posix(), 0, 0))
            return
        values.append(
            (
                path.relative_to(root).as_posix(),
                int(stat.st_mtime_ns),
                int(stat.st_size),
            )
        )

    values: list[tuple[str, int, int]] = []
    if application_id:
        key = identity(application_id)
        append(root / "definitions" / key / "current.json")
        append(root / "installations" / key / "current.json")
        append(root / "runtime_channels" / f"{key}.sqlite3")
        if webspace_id:
            selection_key = identity(f"{webspace_id}:{application_id}")
            append(root / "runtime_selections" / selection_key / "current.json")
        else:
            selection_root = root / "runtime_selections"
            if selection_root.is_dir():
                for path in sorted(selection_root.glob("*/current.json")):
                    append(path)
        if release_digest:
            digest = release_digest.split(":", 1)[-1]
            append(root / "releases" / key / f"{digest}.json")
        else:
            release_root = root / "releases" / key
            if release_root.is_dir():
                for path in sorted(release_root.glob("*.json")):
                    append(path)
        return tuple(values)

    # A scenario-only caller has not carried the Application identity yet.  Its
    # candidate set can still only be changed by active installations or
    # runtime selections.  Track those records, their channels, and only the
    # definitions/releases reachable from them; hundreds of unpublished local
    # definitions are not runtime authority and must not tax every tool call.
    active_keys: set[str] = set()
    active_releases: set[tuple[str, str]] = set()
    installations_root = root / "installations"
    if installations_root.is_dir():
        for path in sorted(installations_root.glob("*/current.json")):
            append(path)
            active_keys.add(path.parent.name)
            try:
                record = _read(path)
                application = str(record.get("application_id") or "").strip()
                digest = str(record.get("installed_release_digest") or "").strip()
            except ApplicationStoreError:
                application = ""
                digest = ""
            if application and digest:
                active_releases.add((identity(application), digest.split(":", 1)[-1]))
    selections_root = root / "runtime_selections"
    if selections_root.is_dir():
        for path in sorted(selections_root.glob("*/current.json")):
            append(path)
            try:
                application = str(_read(path).get("application_id") or "").strip()
            except ApplicationStoreError:
                application = ""
            if application:
                application_key = identity(application)
                active_keys.add(application_key)
                try:
                    digest = str(_read(path).get("release_digest") or "").strip()
                except ApplicationStoreError:
                    digest = ""
                if digest:
                    active_releases.add((application_key, digest.split(":", 1)[-1]))
    channels_root = root / "runtime_channels"
    if channels_root.is_dir():
        for path in sorted(channels_root.glob("*.sqlite3")):
            append(path)
            active_keys.add(path.stem)
    for key in sorted(active_keys):
        append(root / "definitions" / key / "current.json")
    # Releases are immutable and content addressed.  Only the exact releases
    # referenced by an active installation or runtime selection can affect
    # admission.  Scanning every historical release made every cache hit O(N)
    # and amplified a first-paint burst into seconds of filesystem work.
    for key, digest in sorted(active_releases):
        append(root / "releases" / key / f"{digest}.json")
    return tuple(values)


def _runtime_context_key_lock(
    key: tuple[str, str, str, str, str, str],
) -> RLock:
    with _RUNTIME_CONTEXT_CACHE_LOCK:
        return _RUNTIME_CONTEXT_KEY_LOCKS.setdefault(key, RLock())


def _verification_now() -> str:
    """Preserve ordering when several immutable reports share one second."""

    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


ROLE_TEMPLATES: dict[str, tuple[dict[str, Any], ...]] = {
    "classroom": (
        {
            "id": "teacher",
            "title": "Teacher",
            "grants": ["application.manage", "work.assign", "work.review"],
        },
        {
            "id": "student",
            "title": "Student",
            "grants": ["application.use", "work.read", "work.complete"],
            "assignable_to": ["member", "child"],
        },
        {
            "id": "observer",
            "title": "Observer",
            "grants": ["application.use", "work.read"],
            "assignable_to": ["member", "guest"],
        },
    ),
    "household_tasks": (
        {
            "id": "coordinator",
            "title": "Coordinator",
            "grants": ["application.manage", "task.assign", "task.complete"],
        },
        {
            "id": "participant",
            "title": "Participant",
            "grants": ["application.use", "task.read", "task.complete"],
            "assignable_to": ["member", "child"],
        },
        {
            "id": "guest_reader",
            "title": "Guest reader",
            "grants": ["application.use", "task.read"],
            "assignable_to": ["guest"],
        },
    ),
    "dashboard": (
        {
            "id": "operator",
            "title": "Operator",
            "grants": ["application.manage", "dashboard.read", "dashboard.configure"],
        },
        {
            "id": "viewer",
            "title": "Viewer",
            "grants": ["application.use", "dashboard.read"],
            "assignable_to": ["member", "child", "guest"],
        },
    ),
    "moderation": (
        {
            "id": "moderator",
            "title": "Moderator",
            "grants": ["application.manage", "queue.read", "queue.decide"],
            "sensitive": True,
        },
        {
            "id": "reviewer",
            "title": "Reviewer",
            "grants": ["application.use", "queue.read"],
        },
    ),
    "research_review": (
        {
            "id": "lead",
            "title": "Research lead",
            "grants": [
                "application.manage",
                "research.read",
                "research.annotate",
                "research.publish",
            ],
            "sensitive": True,
        },
        {
            "id": "reviewer",
            "title": "Reviewer",
            "grants": ["application.use", "research.read", "research.annotate"],
        },
        {
            "id": "reader",
            "title": "Reader",
            "grants": ["application.use", "research.read"],
            "assignable_to": ["member", "guest"],
        },
    ),
    "media_queue": (
        {
            "id": "curator",
            "title": "Curator",
            "grants": [
                "application.manage",
                "media.read",
                "media.queue",
                "media.remove",
            ],
        },
        {
            "id": "listener",
            "title": "Listener",
            "grants": ["application.use", "media.read", "media.queue"],
            "assignable_to": ["member", "child", "guest"],
        },
    ),
}


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _subject_kind(grant: ApplicationAccessGrant) -> str:
    explicit = str(grant.constraints.get("subject_kind") or "").strip().lower()
    if explicit:
        return explicit
    if grant.subject_ref.startswith("child:") or ":child" in grant.subject_ref:
        return "child"
    if grant.subject_ref.startswith("guest:") or ":guest" in grant.subject_ref:
        return "guest"
    return "user"


def _redacted_account(value: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {
        "application_id",
        "account_id",
        "provider_id",
        "subject_ref",
        "mode",
        "scopes",
        "status",
        "token_expires_at",
        "scope_changed_at",
        "revision",
        "created_at",
        "updated_at",
    }
    return {key: value[key] for key in sorted(allowed) if key in value}


def _subject_ref(value: Any) -> str:
    subject = value if isinstance(value, Mapping) else {}
    kind = str(subject.get("kind") or "").strip()
    identifier = str(subject.get("id") or "").strip()
    return f"{kind}:{identifier}" if kind and identifier else ""


def _display_timestamp(value: Any) -> Any:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return value


def _redacted_device(value: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {
        "device_id",
        "label",
        "status",
        "created_at",
        "expires_at",
        "last_seen_at",
    }
    result = {
        key: (
            _display_timestamp(value[key])
            if key in {"created_at", "expires_at", "last_seen_at"}
            else deepcopy(value[key])
        )
        for key in sorted(allowed)
        if key in value
    }
    subject_ref = _subject_ref(value.get("subject"))
    if subject_ref:
        result["subject_ref"] = subject_ref
    return result


def _redacted_session(value: Mapping[str, Any]) -> dict[str, Any]:
    credential = value.get("tool_credential")
    credential = credential if isinstance(credential, Mapping) else {}
    result = {
        key: (
            _display_timestamp(value[key])
            if key in {"expires_at", "revoked_at"}
            else deepcopy(value[key])
        )
        for key in ("session_id", "device_id", "status", "expires_at", "revoked_at")
        if key in value
    }
    subject_ref = _subject_ref(value.get("subject"))
    if subject_ref:
        result["subject_ref"] = subject_ref
    scope_ref = _subject_ref(credential.get("scope"))
    if scope_ref:
        result["scope_ref"] = scope_ref
    if credential.get("issued_at") is not None:
        result["opened_at"] = _display_timestamp(credential.get("issued_at"))
    key_id = str(value.get("key_id") or "").strip()
    if key_id:
        result["authentication_source"] = (
            "invitation" if key_id.startswith("invite:") else "tool_credential"
        )
    return result


def _person_projection(value: Mapping[str, Any]) -> dict[str, Any]:
    """Add stable presentation fields without inventing profile data."""
    result = deepcopy(dict(value))
    profile = value.get("profile")
    profile = profile if isinstance(profile, Mapping) else {}
    subject_ref = str(value.get("subject_ref") or "").strip()
    fallback_label = subject_ref.partition(":")[2] or subject_ref
    display_label = str(
        profile.get("display_name") or profile.get("preferred_name") or fallback_label
    ).strip()
    display_source = (
        "profile"
        if profile.get("display_name") or profile.get("preferred_name")
        else "subject_ref"
    )
    words = [part for part in display_label.replace("_", " ").split() if part]
    initials = "".join(part[0].upper() for part in words[:2])

    memberships = [
        dict(item)
        for item in value.get("memberships") or ()
        if isinstance(item, Mapping)
    ]
    roles = list(
        dict.fromkeys(
            str(item.get("role") or "").strip()
            for item in memberships
            if str(item.get("role") or "").strip()
        )
    )
    access = [
        dict(item)
        for item in value.get("application_access") or ()
        if isinstance(item, Mapping)
    ]
    result.update(
        {
            "display_label": display_label or subject_ref,
            "display_label_source": display_source,
            "initials": initials,
            "membership_summary": ", ".join(roles),
            "membership_count": len(memberships),
            "primary_role": roles[0] if roles else "",
            "application_access_count": len(access),
            "eligible_for_application_access": True,
        }
    )
    return result


class ApplicationAccessManagementService:
    """Shared read/write model for Applications, Users & Access, Builder and chat."""

    def __init__(self, applications: ApplicationService) -> None:
        self.applications = applications
        self.store = applications.store
        self.access = ApplicationAccessService(applications)

    def _document_path(self, collection: str, key: str) -> Path:
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()
        return self.store.root / collection / f"{digest}.json"

    def _verification_release(
        self,
        application_id: str,
        release_digest: str,
        *,
        candidate_release: ApplicationRelease | None,
    ) -> ApplicationRelease:
        """Resolve a persisted release or an immutable pre-publication projection."""

        if candidate_release is None:
            return self.store.get_release(application_id, release_digest)
        if candidate_release.application_id != application_id:
            raise ApplicationAccessError(
                "candidate Application release belongs to another Application"
            )
        if candidate_release.release_digest != release_digest:
            raise ApplicationAccessError(
                "candidate Application release digest does not match verification target"
            )
        return candidate_release

    def _resolve_runtime_context_uncached(
        self,
        *,
        skill_name: str,
        requested_application_id: str = "",
        requested_release_digest: str = "",
        requested_scenario_id: str = "",
        webspace_id: str = "",
    ) -> dict[str, Any] | None:
        def release_delivers_skill(release: ApplicationRelease) -> bool:
            project_release = release.project_release
            return any(
                item.kind == "skill" and item.artifact_id == skill_name
                for item in project_release.components
            ) or any(
                item.kind == "skill" and item.artifact_id == skill_name
                for item in project_release.resolved_dependencies
            )

        def application_uses_scenario(candidate: Mapping[str, Any]) -> bool:
            try:
                application = self.store.get_application(
                    str(candidate["application_id"])
                )
            except FileNotFoundError:
                application = None
            if application is not None and any(
                str(item.get("presentation_ref") or "")
                == f"scenario:{requested_scenario_id}"
                for item in application.entrypoints
            ):
                return True
            release = candidate["release"]
            return any(
                item.kind == "scenario" and item.artifact_id == requested_scenario_id
                for item in release.project_release.components
            ) or any(
                item.kind == "scenario" and item.artifact_id == requested_scenario_id
                for item in release.project_release.resolved_dependencies
            )

        candidates: list[dict[str, Any]] = []
        exact_selection = None
        if requested_application_id and webspace_id:
            try:
                exact_selection = self.store.get_runtime_selection(
                    webspace_id, requested_application_id
                )
            except FileNotFoundError:
                exact_selection = None
            selected_values = (exact_selection,) if exact_selection is not None else ()
        elif webspace_id:
            # The compatibility caller still has a real host. Its prepared
            # relation is addressed by that host, not a node-wide enumeration.
            from .registry_navigation import NavigationProjectionUnavailable
            try:
                selected_values = self.store.list_webspace_runtime_selections(webspace_id)
            except NavigationProjectionUnavailable as exc:
                raise ApplicationAccessError("Application runtime context unavailable") from exc
        elif requested_application_id:
            edition = self.store.read_application_runtime_channel(requested_application_id).selected_edition
            selected_values = (edition,) if edition is not None else ()
        else:
            selected_values = self.store.list_selected_runtime_editions()

        def selection_fields(value):
            if isinstance(value, SelectedRuntimeEdition):
                return {"runtime_selection": None, "selected_edition": value.to_dict()}
            return {"runtime_selection": value.to_dict() if value else None}
        selected = {
            (item.application_id, item.release_digest): item
            for item in selected_values
        }
        # A shared-skill lookup does not carry the provider Application id.
        # The host's exact channel is still authoritative for each provider;
        # do not re-admit its installed Stable beside its selected Beta.
        selected_by_application = (
            {item.application_id: item for item in selected_values}
            if webspace_id else {}
        )
        if requested_application_id:
            try:
                exact_installation = self.store.get_installation(
                    requested_application_id
                )
            except FileNotFoundError:
                exact_installation = None
            installations = (
                (exact_installation,) if exact_installation is not None else ()
            )
        else:
            installations = self.store.list_installations()
        for installation in installations:
            if installation.status != "active":
                continue
            active_selection = selected_by_application.get(installation.application_id)
            if (
                active_selection is not None
                and installation.installed_release_digest
                != active_selection.release_digest
            ):
                # A webspace runtime selection is the exact active channel for
                # this Application. Keeping the installed Stable release as a
                # second candidate made every Stable+Trial caller ambiguous
                # until the client happened to receive a release digest.
                continue
            release = self.store.get_release(
                installation.application_id,
                installation.installed_release_digest,
            )
            if not release_delivers_skill(release):
                continue
            selection = selected.get(
                (installation.application_id, release.release_digest)
            )
            candidates.append(
                {
                    "application_id": installation.application_id,
                    "release_digest": release.release_digest,
                    "permission_profile_digest": release.permission_profile.digest,
                    "installation_revision": installation.revision,
                    **selection_fields(selection),
                    "release": release,
                }
            )
        installed_identities = {
            (item["application_id"], item["release_digest"]) for item in candidates
        }
        for selection in selected.values():
            identity = (selection.application_id, selection.release_digest)
            if identity in installed_identities:
                continue
            try:
                release = self.store.get_release(*identity)
            except FileNotFoundError:
                continue
            if not release_delivers_skill(release):
                continue
            candidates.append(
                {
                    "application_id": selection.application_id,
                    "release_digest": release.release_digest,
                    "permission_profile_digest": release.permission_profile.digest,
                    "installation_revision": None,
                    **selection_fields(selection),
                    "release": release,
                }
            )
        if requested_application_id:
            candidates = [
                item
                for item in candidates
                if item["application_id"] == requested_application_id
            ]
        if requested_release_digest:
            candidates = [
                item
                for item in candidates
                if item["release_digest"] == requested_release_digest
            ]
        if requested_scenario_id:
            candidates = [
                item for item in candidates if application_uses_scenario(item)
            ]
        if not candidates:
            return None
        if len(candidates) != 1:
            raise ApplicationAccessError("Application runtime context is ambiguous")
        result = candidates[0]
        logical = result.get("selected_edition")
        if logical is not None:
            # Legacy ingress cannot turn a logical Trial observation into a
            # scoped invocation. The admitted InvocationEnvelope path owns
            # logical provider binding and still checks the caller's scope.
            if logical["runtime_root_ref"] != "workspace":
                raise ApplicationAccessError("Application runtime context requires an actual Webspace placement")
            if result["installation_revision"] is None:
                raise ApplicationAccessError("Selected Workspace edition requires its exact installation")
        return result

    def resolve_runtime_context(
        self,
        *,
        skill_name: str,
        requested_application_id: str = "",
        requested_release_digest: str = "",
        requested_scenario_id: str = "",
        webspace_id: str = "",
    ) -> dict[str, Any] | None:
        """Resolve against a digest-like filesystem projection with single-flight reuse.

        First-paint data sources commonly ask the same shared provider for labels
        and records in parallel. Re-reading every Application release for both
        calls adds contention but no authority. The signature covers every
        collection that can change the answer and therefore also invalidates
        across a CLI or another process.
        """

        key = (
            str(self.store.root),
            str(skill_name),
            str(requested_application_id),
            str(requested_release_digest),
            str(requested_scenario_id),
            str(webspace_id),
        )
        started = time.perf_counter()
        key_lock = _runtime_context_key_lock(key)
        with key_lock:
            signature = _runtime_authority_signature(
                self.store.root,
                application_id=requested_application_id,
                release_digest=requested_release_digest,
                webspace_id=webspace_id,
            )
            with _RUNTIME_CONTEXT_CACHE_LOCK:
                cached = _RUNTIME_CONTEXT_CACHE.get(key)
            if cached is not None and cached[0] == signature:
                _log.debug(
                    "application runtime context profile skill=%s cache_hit=true duration_ms=%.1f",
                    skill_name,
                    (time.perf_counter() - started) * 1000.0,
                )
                return dict(cached[1]) if cached[1] is not None else None

            result = self._resolve_runtime_context_uncached(
                skill_name=skill_name,
                requested_application_id=requested_application_id,
                requested_release_digest=requested_release_digest,
                requested_scenario_id=requested_scenario_id,
                webspace_id=webspace_id,
            )
            stable_signature = _runtime_authority_signature(
                self.store.root,
                application_id=requested_application_id,
                release_digest=requested_release_digest,
                webspace_id=webspace_id,
            )
            if stable_signature != signature:
                result = self._resolve_runtime_context_uncached(
                    skill_name=skill_name,
                    requested_application_id=requested_application_id,
                    requested_release_digest=requested_release_digest,
                    requested_scenario_id=requested_scenario_id,
                    webspace_id=webspace_id,
                )
                stable_signature = _runtime_authority_signature(
                    self.store.root,
                    application_id=requested_application_id,
                    release_digest=requested_release_digest,
                    webspace_id=webspace_id,
                )
            with _RUNTIME_CONTEXT_CACHE_LOCK:
                _RUNTIME_CONTEXT_CACHE[key] = (
                    stable_signature,
                    dict(result) if result is not None else None,
                )
            _log.debug(
                "application runtime context profile skill=%s cache_hit=false duration_ms=%.1f",
                skill_name,
                (time.perf_counter() - started) * 1000.0,
            )
            return dict(result) if result is not None else None

    @staticmethod
    def runtime_permission(
        *,
        side_effects: str,
        application_access: Mapping[str, Any],
        component_capabilities: Iterable[str],
    ) -> tuple[str, str]:
        explicit_permission = (
            str(application_access.get("permission") or "").strip().lower()
        )
        explicit_capability = (
            str(application_access.get("capability") or "").strip().lower()
        )
        if explicit_permission and explicit_capability:
            return explicit_permission, explicit_capability
        effects = str(side_effects or "").strip().lower().replace("-", "_")
        permission_by_effect = {
            "safe": "workspace.read",
            "none": "workspace.read",
            "read": "workspace.read",
            "read_only": "workspace.read",
            "readonly": "workspace.read",
            "ui_navigation": "workspace.read",
            "local_write": "workspace.write",
            "runtime_write": "workspace.write",
            "destructive": "workspace.write",
            "external_io": "network.egress",
            "external_write": "network.egress",
            "network": "network.egress",
            "cross_node": "network.egress",
            "device_control": "devices.control",
        }
        admitted = tuple(
            sorted(
                {
                    str(item).strip().lower()
                    for item in component_capabilities
                    if str(item).strip()
                }
            )
        )
        preferred = (
            "secrets.use",
            "secrets.read",
            "secrets.write",
            "notifications.send",
            "background.run",
            "external_provider.use",
            "llm.generate",
            "model.use",
        )
        # Tool-level declarations are the narrowest authority.  A skill can
        # advertise broad implementation capabilities (for example
        # ``secrets.read``) without making every read-only tool a secret read.
        # Prefer the concrete tool effect and use component capabilities only
        # when the tool has no mappable effect.
        permission = explicit_permission or permission_by_effect.get(effects, "")
        permission = permission or next(
            (item for item in preferred if item in admitted), ""
        )
        # A simple Application may use its permission IDs as role actions. More
        # expressive applications can override this with a domain capability in
        # the tool's application_access declaration.
        capability = explicit_capability or permission
        return permission, capability

    def record_runtime_observation(
        self,
        *,
        application_id: str,
        subject_ref: str,
        permission_id: str,
        actor_chain: Mapping[str, Any],
        outcome: str,
        grant_id: str = "",
        network_destination: str = "",
        data_categories: Iterable[str] = (),
    ) -> dict[str, Any]:
        return self.store.append_application_access_audit(
            {
                "occurred_at": utc_now(),
                "action": "runtime_observation",
                "application_id": application_id,
                "subject_ref": subject_ref,
                "permission_id": permission_id,
                "outcome": outcome,
                "grant_id": str(grant_id or "").strip(),
                "network_destination": str(network_destination or "").strip(),
                "data_categories": sorted(
                    {str(item).strip() for item in data_categories if str(item).strip()}
                ),
                "actor_chain": dict(actor_chain),
            }
        )

    def simulate(
        self,
        application_id: str,
        *,
        release_digest: str,
        subject_ref: str,
        permission_id: str,
        app_capability: str,
        application_roles: Iterable[str],
        permission_ceiling: Iterable[str],
        explicit_denies: Iterable[str] = (),
        constraints: Mapping[str, Any] | None = None,
        actor_chain: Mapping[str, Any] | None = None,
        component_capabilities: Iterable[str] = (),
    ) -> dict[str, Any]:
        release = self.store.get_release(application_id, release_digest)
        grant = ApplicationAccessGrant(
            grant_id="simulation:application-access",
            subject_ref=subject_ref,
            application_id=application_id,
            application_roles=tuple(application_roles),
            permission_ceiling=tuple(permission_ceiling),
            explicit_denies=tuple(explicit_denies),
            constraints=dict(constraints or {}),
            issuer_ref="system:policy-simulator",
            reviewed_permission_profile_digest=release.permission_profile.digest,
        )
        decision = evaluate_application_access(
            profile=release.permission_profile,
            roles=release.application_roles,
            grant=grant,
            permission_id=permission_id,
            app_capability=app_capability,
            actor_chain={
                "application_id": application_id,
                "subject_ref": subject_ref,
                **dict(actor_chain or {}),
            },
            component_capabilities=component_capabilities,
        )
        return {"simulation": True, "persisted": False, "decision": decision.to_dict()}

    def put_connected_account(
        self,
        application_id: str,
        value: Mapping[str, Any],
        *,
        expected_revision: int,
        candidate_permission_profile: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        release_digest = str(value.get("release_digest") or "").strip()
        if candidate_permission_profile is None:
            permission_profile = self.store.get_release(
                application_id, release_digest
            ).permission_profile
        else:
            try:
                permission_profile = ApplicationPermissionProfile.from_mapping(
                    candidate_permission_profile
                )
            except Exception as exc:
                raise ApplicationAccessError(
                    "candidate connected-account permission profile is invalid"
                ) from exc
        provider_id = str(value.get("provider_id") or "").strip().lower()
        declared = {
            str(item.get("id") or "").strip().lower(): item
            for item in permission_profile.external_providers
        }
        if provider_id not in declared:
            raise ApplicationAccessError("connected account provider is not declared")
        provider = declared[provider_id]
        account_id = str(value.get("account_id") or "").strip()
        subject_ref = str(value.get("subject_ref") or "").strip()
        mode = str(value.get("mode") or "delegated_user").strip().lower()
        status = str(value.get("status") or "missing").strip().lower()
        scopes = sorted(
            {
                str(item).strip()
                for item in value.get("scopes") or ()
                if str(item).strip()
            }
        )
        if not account_id or not subject_ref:
            raise ApplicationAccessError("connected account identity is required")
        if mode not in {"delegated_user", "app_service"}:
            raise ApplicationAccessError("connected account mode is invalid")
        allowed_modes = {
            str(item).strip().lower()
            for item in provider.get("account_modes")
            or ("delegated_user", "app_service")
            if str(item).strip()
        }
        if mode not in allowed_modes:
            raise ApplicationAccessError(
                "connected account mode is not declared for provider"
            )
        if status not in {"missing", "connected", "expired", "revoked", "denied"}:
            raise ApplicationAccessError("connected account status is invalid")
        declared_scopes = {
            str(item).strip()
            for item in provider.get("scopes") or ()
            if str(item).strip()
        }
        unknown_scopes = sorted(set(scopes) - declared_scopes)
        if unknown_scopes:
            raise ApplicationAccessError(
                "connected account scopes are not declared: "
                + ", ".join(unknown_scopes)
            )
        try:
            expected = int(expected_revision)
        except (TypeError, ValueError) as exc:
            raise ApplicationAccessError(
                "connected account expected_revision must be an integer"
            ) from exc
        if expected < 0:
            raise ApplicationAccessError(
                "connected account expected_revision must be non-negative"
            )
        now = utc_now()
        path = self._document_path(
            "connected_accounts", f"{application_id}\0{account_id}"
        )
        token_expires_at = value.get("token_expires_at")
        expiry = _parse_time(str(token_expires_at or ""))
        if status == "connected" and expiry and expiry <= datetime.now(timezone.utc):
            status = "expired"
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            previous = _read(path) if path.is_file() else {}
            observed = int(previous.get("revision") or 0)
            if observed != expected:
                raise ApplicationAccessError(
                    "connected account revision conflict: "
                    f"expected {expected}, observed {observed}"
                )
            previous_scopes = sorted(
                {
                    str(item).strip()
                    for item in previous.get("scopes") or ()
                    if str(item).strip()
                }
            )
            scope_changed_at = value.get("scope_changed_at")
            if previous and previous_scopes != scopes and not scope_changed_at:
                scope_changed_at = now
            record = {
                "schema": "adaos.application.connected_account.v1",
                "application_id": application_id,
                "release_digest": release_digest,
                "permission_profile_digest": permission_profile.digest,
                "account_id": account_id,
                "provider_id": provider_id,
                "subject_ref": subject_ref,
                "mode": mode,
                "scopes": scopes,
                "status": status,
                "token_expires_at": token_expires_at,
                "scope_changed_at": scope_changed_at,
                "revision": observed + 1,
                "created_at": str(
                    previous.get("created_at") or value.get("created_at") or now
                ),
                "updated_at": now,
            }
            atomic_write_json(path, record)
        self.store.append_application_access_audit(
            {
                "occurred_at": now,
                "action": "connected_account_state",
                "application_id": application_id,
                "subject_ref": subject_ref,
                "provider_id": provider_id,
                "account_id": account_id,
                "status": status,
                "scopes": scopes,
                "previous_scopes": previous_scopes,
                "scope_changed": bool(previous and previous_scopes != scopes),
                "reviewed_permission_profile_digest": permission_profile.digest,
            }
        )
        return _redacted_account(record)

    def approve_missing_runtime_grant(
        self,
        *,
        application_id: str,
        release_digest: str,
        permission_profile_digest: str,
        subject_ref: str,
        permission_id: str,
        approval_id: str,
        issuer_ref: str,
        runtime_root_ref: str = "workspace",
        resource_ref: str | None = None,
        intent_digest: str | None = None,
        expires_at: str | None = None,
        source_grant_id: str | None = None,
        source_grant_revision: int | None = None,
        app_capability: str | None = None,
    ) -> ApplicationAccessGrant:
        """Materialize an explicitly approved, least-privilege runtime grant.

        A folder approval can narrow a current role to the reviewed permission
        and resource. Assigning a new role requires the dedicated role review.
        """

        release = self.store.get_release(application_id, release_digest)
        profile = release.permission_profile
        if profile.digest != str(permission_profile_digest or "").strip():
            raise ApplicationAccessError(
                "pending action reviewed another Application permission profile"
            )
        permission = str(permission_id or "").strip()
        if permission not in profile.flat_permissions:
            raise ApplicationAccessError(
                "pending action permission is not declared by the Application release"
            )
        role_ids = ()
        platform_role = None
        consent_source = None
        if release.application_roles:
            if not resource_ref or not source_grant_id or not app_capability:
                raise ApplicationAccessError("Application role selection is required before granting runtime access")
            source = self.store.get_application_access_grant(source_grant_id)
            if (source.application_id != application_id or source.subject_ref != subject_ref
                    or source.revision != source_grant_revision or source.status != "active"
                    or source.runtime_root_ref != runtime_root_ref or source.reviewed_permission_profile_digest != profile.digest
                    or not resource_consent_can_narrow_grant(source, resource_ref) or permission in source.explicit_denies):
                raise ApplicationAccessError("Application role access has changed")
            role_ids = resource_consent_roles(profile, release.application_roles, source,
                                              permission_id=permission, app_capability=app_capability)
            if not role_ids:
                raise ApplicationAccessError("Application role does not grant the reviewed operation")
            platform_role = source.constraints.get("platform_role") or "member"
            consent_source = source.constraints.get("consent_source_grant")
            if consent_source is None:
                consent_source = {"id": source.grant_id, "revision": source.revision}
            else:
                parent = self.store.get_application_access_grant(consent_source["id"])
                if not application_consent_source_is_current(source, {parent.grant_id: parent}):
                    raise ApplicationAccessError("Application role access has changed")
        approval = str(approval_id or "").strip()
        if not approval:
            raise ApplicationAccessError("pending action approval identity is required")
        constraints: dict[str, Any] = {
            "managed_by": "runtime.pending_action",
            "approval_id": approval,
            "runtime_root_ref": runtime_root_ref,
        }
        if resource_ref:
            constraints["partition_scope"] = [resource_ref]
            constraints["resource_scope"] = [resource_ref]
        if platform_role:
            constraints["platform_role"] = platform_role
        if consent_source:
            constraints["consent_source_grant"] = consent_source
        if intent_digest:
            if not resource_ref or not expires_at:
                raise ApplicationAccessError("one-use approval requires an expiring resource grant")
            constraints["intent_digest"] = intent_digest
        return self.access.grant_access(
            application_id,
            release_digest=release_digest,
            subject_ref=subject_ref,
            application_roles=role_ids,
            issuer_ref=issuer_ref,
            idempotency_key=f"runtime-pending:{approval}",
            permission_ceiling=(permission,),
            constraints=constraints,
            expires_at=expires_at,
        )

    def connected_accounts(
        self,
        application_id: str | None = None,
        *,
        subject_ref: str | None = None,
    ) -> list[dict[str, Any]]:
        parent = self.store.root / "connected_accounts"
        values = (
            [_read(path) for path in parent.glob("*.json")] if parent.is_dir() else []
        )
        now = datetime.now(timezone.utc)
        redacted = []
        for item in sorted(
            values,
            key=lambda value: (
                str(value.get("application_id")),
                str(value.get("account_id")),
            ),
        ):
            if (application_id and item.get("application_id") != application_id) or (
                subject_ref and item.get("subject_ref") != subject_ref
            ):
                continue
            account = _redacted_account(item)
            expiry = _parse_time(str(account.get("token_expires_at") or ""))
            if account.get("status") == "connected" and expiry and expiry <= now:
                account["status"] = "expired"
            redacted.append(account)
        return redacted

    def privacy_report(
        self, application_id: str, *, release_digest: str
    ) -> dict[str, Any]:
        release = self.store.get_release(application_id, release_digest)
        audit = self.store.list_application_access_audit(application_id=application_id)
        return self._privacy_report_from_audit(release, audit)

    @staticmethod
    def _privacy_report_from_audit(
        release: ApplicationRelease, audit: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        observations = [
            item
            for item in audit
            if item.get("action") == "runtime_observation"
            or item.get("runtime_observation") is True
        ]
        observed_permissions = sorted(
            {
                str(item.get("permission_id"))
                for item in observations
                if item.get("permission_id")
            }
        )
        destinations = sorted(
            {
                str(item.get("network_destination"))
                for item in observations
                if item.get("network_destination")
            }
        )
        data_categories = sorted(
            {
                str(category)
                for item in observations
                for category in item.get("data_categories") or ()
                if str(category).strip()
            }
        )
        counts = {
            prefix: sum(
                1
                for item in observations
                if str(item.get("permission_id") or "").startswith(prefix)
            )
            for prefix in (
                "llm.",
                "model.",
                "secrets.",
                "notifications.",
                "background.",
            )
        }
        return {
            "schema": "adaos.application.privacy_report.v1",
            "application_id": release.application_id,
            "release_digest": release.release_digest,
            "permission_profile_digest": release.permission_profile.digest,
            "declared": {
                "permissions": list(release.permission_profile.flat_permissions),
                "data_categories": list(
                    release.permission_profile.data_practices.get("collected") or ()
                ),
                "external_providers": [
                    dict(item) for item in release.permission_profile.external_providers
                ],
                "privacy_labels": dict(release.permission_profile.privacy_labels),
            },
            "observed": {
                "permissions": observed_permissions,
                "data_categories": data_categories,
                "network_destinations": destinations,
                "model_calls": counts["llm."] + counts["model."],
                "secret_uses": counts["secrets."],
                "notifications": counts["notifications."],
                "background_runs": counts["background."],
            },
        }

    def access_reviews(
        self,
        *,
        application_id: str | None = None,
        now: datetime | None = None,
        stale_days: int = 90,
    ) -> list[dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        cutoff = current - timedelta(days=max(1, stale_days))
        audit = self.store.list_application_access_audit(application_id=application_id)
        last_use: dict[str, datetime] = {}
        for item in audit:
            grant_id = str(item.get("grant_id") or "")
            observed = _parse_time(str(item.get("occurred_at") or ""))
            if (
                grant_id
                and observed
                and (grant_id not in last_use or observed > last_use[grant_id])
            ):
                last_use[grant_id] = observed
        findings: list[dict[str, Any]] = []
        for grant in self.store.list_application_access_grants(application_id):
            if grant.status != "active":
                continue
            kind = _subject_kind(grant)
            expiry = _parse_time(grant.expires_at)
            updated = _parse_time(grant.updated_at)
            reasons = []
            if kind == "guest" and (
                expiry is None or expiry > current + timedelta(days=30)
            ):
                reasons.append("long_lived_guest")
            if last_use.get(grant.grant_id, updated or current) < cutoff:
                reasons.append("unused_grant")
            if grant.constraints.get("device_status") in {"stale", "revoked"}:
                reasons.append("stale_device")
            if any(is_high_risk_permission(item) for item in grant.permission_ceiling):
                reasons.append("sensitive_access")
            if reasons:
                findings.append(
                    {
                        "finding_id": "review."
                        + hashlib.sha256(
                            (grant.grant_id + "|" + "|".join(reasons)).encode()
                        ).hexdigest()[:20],
                        "application_id": grant.application_id,
                        "subject_ref": grant.subject_ref,
                        "grant_id": grant.grant_id,
                        "reasons": reasons,
                        "recommended_action": "review_or_revoke",
                    }
                )
        for account in self.connected_accounts(application_id):
            if account.get("status") in {"expired", "revoked"}:
                findings.append(
                    {
                        "finding_id": f"review.account.{account['account_id']}",
                        "application_id": application_id,
                        "subject_ref": account.get("subject_ref"),
                        "account_id": account["account_id"],
                        "reasons": ["unused_or_inactive_connected_account"],
                        "recommended_action": "reconnect_or_remove",
                    }
                )
        seen_updates: set[tuple[str, str, str]] = set()
        for item in audit:
            if item.get("action") != "update_review" or not item.get("review_required"):
                continue
            identity = (
                str(item.get("application_id") or ""),
                str(item.get("old_release_digest") or ""),
                str(item.get("new_release_digest") or ""),
            )
            if identity in seen_updates:
                continue
            seen_updates.add(identity)
            findings.append(
                {
                    "finding_id": "review.update."
                    + hashlib.sha256("|".join(identity).encode()).hexdigest()[:20],
                    "application_id": identity[0],
                    "reasons": ["newly_elevated_permissions_or_roles"],
                    "old_release_digest": identity[1],
                    "new_release_digest": identity[2],
                    "affected_users": item.get("affected_users") or {},
                    "recommended_action": "review_update_before_resume",
                }
            )
        return findings

    def anomalies(
        self, application_id: str, *, release_digest: str
    ) -> list[dict[str, Any]]:
        report = self.privacy_report(application_id, release_digest=release_digest)
        release = self.store.get_release(application_id, release_digest)
        grants = self.store.list_application_access_grants(application_id)
        return self._anomalies_from_report(release, report, grants)

    @staticmethod
    def _anomalies_from_report(release, report, grants) -> list[dict[str, Any]]:
        declared = set(report["declared"]["permissions"])
        findings = [
            {
                "kind": "unexpected_permission",
                "permission_id": permission,
                "severity": "high" if is_high_risk_permission(permission) else "medium",
            }
            for permission in report["observed"]["permissions"]
            if permission not in declared
        ]
        provider_hosts = {
            str(item.get("destination") or item.get("host") or "").strip().lower()
            for item in report["declared"]["external_providers"]
        }
        findings.extend(
            {
                "kind": "unexpected_network_destination",
                "destination": destination,
                "severity": "high",
            }
            for destination in report["observed"]["network_destinations"]
            if destination.lower() not in provider_hosts
        )
        role_counts: dict[str, int] = {}
        for grant in grants:
            if grant.status != "active":
                continue
            for role_id in grant.application_roles:
                role_counts[role_id] = role_counts.get(role_id, 0) + 1
        sensitive_roles = {
            role.role_id for role in release.application_roles if role.sensitive
        }
        findings.extend(
            {
                "kind": "broad_sensitive_role_assignment",
                "role_id": role_id,
                "assignment_count": count,
                "severity": "high",
            }
            for role_id, count in sorted(role_counts.items())
            if role_id in sensitive_roles and count >= 3
        )
        return findings

    @observe_read("application_access")
    def permission_settings(
        self, application_id: str, *, webspace_id: str, subject_ref: str, is_local_owner: bool = False,
    ) -> dict[str, Any]:
        from .invocation_authority import ApplicationInvocationAuthority

        selected = ApplicationInvocationAuthority(self.store.state_dir).selected(webspace_id, application_id)
        identity = selected.identity
        release = selected.release
        grants = tuple(
            grant for grant in self.store.list_application_access_grants(application_id, subject_ref=subject_ref)
            if grant.runtime_root_ref == identity.runtime_root_ref
            and grant.reviewed_permission_profile_digest == identity.permission_profile_digest
        )
        grants_by_id = {grant.grant_id: grant for grant in grants}
        last_use: dict[str, dict[str, Any]] = {}
        for item in self.store.list_application_access_audit(application_id=application_id, subject_ref=subject_ref, limit=200):
            chain = item.get("actor_chain") or {}
            if (item.get("action") != "permission_used" or item.get("subject_ref") != subject_ref
                    or (chain.get("runtime_root_ref") or "workspace") != identity.runtime_root_ref):
                continue
            last_use.setdefault(item["permission_id"], {
                "timestamp": item.get("occurred_at"),
                "skill_ref": chain.get("component_ref"), "resource_ref": chain.get("resource_ref"),
            })
        permissions = []
        for declaration in (*release.permission_profile.required, *release.permission_profile.optional):
            permission = declaration.permission_id
            entries = []
            for grant in grants:
                allowed = permission in grant.permission_ceiling
                denied = permission in grant.explicit_denies
                asked = permission in grant.constraints.get("ask_each_time", ())
                preference = _folder_read_preference(release.permission_profile, grant, permission)
                if not (allowed or denied or asked or preference):
                    continue
                active = (grant.status == "active" and (grant.expires_at is None or grant.expires_at > utc_now())
                          and application_consent_source_is_current(grant, grants_by_id))
                decision = "revoked" if not active else (
                    "deny" if denied else "ask" if asked else "once" if grant.constraints.get("intent_digest")
                    else "allow" if allowed else "default"
                )
                editable = active and decision != "once" and (is_local_owner or grant.issuer_ref == subject_ref)
                choices = ["ask", "deny"]
                if allowed or not preference:
                    choices.insert(0, "allow")
                if preference:
                    choices.insert(0, "default")
                entries.append({"grant_id": grant.grant_id, "revision": grant.revision, "decision": decision,
                                "resources": list(grant.partition_scope), "editable": editable, "choices": choices})
            permissions.append({"id": permission, "purpose": declaration.purpose, "last_use": last_use.get(permission),
                                "entries": entries})
        return {"application_id": application_id, "title": selected.application_title,
                "runtime_root_ref": identity.runtime_root_ref, "permissions": permissions}

    def set_permission_choice(
        self, application_id: str, *, webspace_id: str, subject_ref: str,
        grant_id: str, expected_revision: int, permission: str, choice: str, is_local_owner: bool = False,
    ) -> dict[str, Any]:
        from .invocation_authority import ApplicationInvocationAuthority

        selected = ApplicationInvocationAuthority(self.store.state_dir).selected(webspace_id, application_id)
        identity = selected.identity
        grant = self.store.get_application_access_grant(grant_id)
        source = grant.constraints.get("consent_source_grant")
        if source:
            parent = self.store.get_application_access_grant(source["id"])
            if not application_consent_source_is_current(grant, {parent.grant_id: parent}):
                raise PermissionError("The Application role used for this permission is no longer current")
        ask = set(grant.constraints.get("ask_each_time", ()))
        allowed, denied = set(grant.permission_ceiling), set(grant.explicit_denies)
        preference = _folder_read_preference(selected.release.permission_profile, grant, permission)
        if (grant.application_id != application_id or grant.subject_ref != subject_ref
                or not (is_local_owner or grant.issuer_ref == subject_ref)
                or grant.runtime_root_ref != identity.runtime_root_ref
                or grant.reviewed_permission_profile_digest != identity.permission_profile_digest
                or grant.status != "active" or grant.constraints.get("intent_digest")
                or grant.expires_at is not None and grant.expires_at <= utc_now()
                or (not preference and permission not in allowed | denied | ask)):
            raise PermissionError("Permission must belong to a current editable grant in this Application")
        if preference and choice == "allow" and permission not in allowed:
            raise PermissionError("Folder access requires consent for the selected folder")
        choices = {"allow": allowed, "deny": denied, "ask": ask}
        if choice not in choices and (choice != "default" or not preference):
            raise ValueError("Invalid permission choice")
        for permissions in choices.values():
            permissions.discard(permission)
        if choice != "default":
            choices[choice].add(permission)
        changed = self.access.change_access(
            grant_id, release_digest=identity.release_digest, application_roles=grant.application_roles,
            issuer_ref=subject_ref, expected_revision=expected_revision,
            permission_ceiling=tuple(sorted(allowed)), explicit_denies=tuple(sorted(denied)),
            constraints=dict(grant.constraints) | {"ask_each_time": sorted(ask)},
        )
        return {"revision": changed.revision, "decision": choice}

    @observe_read("application_access")
    def application_detail(
        self,
        application_id: str,
        *,
        release_digest: str | None = None,
        activity_limit: int = 50,
    ) -> dict[str, Any]:
        with read_phase("definition"):
            application = self.store.get_application(application_id)
        installation = None
        try:
            installation = self.store.get_installation(application_id)
        except FileNotFoundError:
            pass
        digest = release_digest or (
            installation.installed_release_digest if installation else ""
        )
        if not digest:
            channels = self.store.get_channels(application_id).get("channels") or {}
            digest = str(channels.get("stable") or channels.get("prerelease") or "")
        if not digest:
            releases = self.store.list_releases(application_id)
            digest = releases[-1].release_digest if releases else ""
        with read_phase("release"):
            release = self.store.get_release(application_id, digest)
        with read_phase("grants"):
            grants = self.store.list_application_access_grants(application_id)
        with read_phase("verification_reports"):
            reports = self.list_verification_reports(application_id)
        latest_report = next(
            (item for item in reports if item.get("release_digest") == digest), None
        )
        audit_limit = max(1, min(int(activity_limit), 200))
        # One source observation feeds activity, privacy, badges and anomalies.
        # Keep the existing privacy window (200), independently of UI pagination.
        with read_phase("audit"):
            activity = self.store.list_application_access_audit(
                application_id=application_id, limit=max(200, audit_limit + 1),
            )
        with read_phase("privacy"):
            privacy = self._privacy_report_from_audit(release, activity[:200])
            anomalies = self._anomalies_from_report(release, privacy, grants)
            badges = self._privacy_badges_from_report(privacy, anomalies)
        with read_phase("connected_accounts"):
            accounts = self.connected_accounts(application_id)
        return {
            "schema": "adaos.application.access_surface.v1",
            "application": application.to_dict(),
            "release": release.to_dict(),
            "installation": installation.to_dict() if installation else None,
            "sections": {
                "permissions": {
                    "profile": release.permission_profile.to_dict(),
                    "digest": release.permission_profile.digest,
                    "privacy_report": privacy,
                    "badges": badges,
                },
                "access": [item.to_dict() for item in grants],
                "roles": [item.to_dict() for item in release.application_roles],
                "connected_accounts": accounts,
                "release_readiness": latest_report,
                "activity": list(activity[:audit_limit]),
                "activity_page": {
                    "limit": audit_limit,
                    "has_more": len(activity) > audit_limit,
                },
            },
        }

    def users_access(
        self,
        personalization: Mapping[str, Any] | None = None,
        *,
        activity_limit: int = 50,
        sections: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        requested = frozenset(sections) if sections is not None else None
        grant_sections = {"people", "guests", "children", "subjects", "sessions", "application_access", "permissions"}
        grants = (
            self.store.list_application_access_grants()
            if requested is None or not requested.isdisjoint(grant_sections)
            else ()
        )
        people: dict[str, dict[str, Any]] = {}
        for grant in grants:
            item = people.setdefault(
                grant.subject_ref,
                {
                    "subject_ref": grant.subject_ref,
                    "kind": _subject_kind(grant),
                    "application_access": [],
                },
            )
            item["application_access"].append(grant.to_dict())
        directory = dict(personalization or {})
        profiles = {
            str(item.get("user_id") or ""): {
                key: item.get(key)
                for key in (
                    "display_name",
                    "preferred_name",
                    "locale",
                    "language",
                    "timezone",
                    "metadata_only",
                )
            }
            for item in directory.get("profiles") or ()
            if isinstance(item, Mapping) and str(item.get("user_id") or "")
        }
        membership_by_subject: dict[str, list[dict[str, Any]]] = {}
        for membership in directory.get("memberships") or ():
            if not isinstance(membership, Mapping):
                continue
            subject = membership.get("subject") or {}
            subject_ref = (
                f"{subject.get('kind')}:{subject.get('id')}"
                if isinstance(subject, Mapping)
                and subject.get("kind")
                and subject.get("id")
                else ""
            )
            if subject_ref:
                membership_by_subject.setdefault(subject_ref, []).append(
                    {
                        key: membership.get(key)
                        for key in ("scope", "role", "status", "expires_at")
                    }
                )
        for user in directory.get("users") or ():
            if not isinstance(user, Mapping):
                continue
            subject = user.get("subject") or {}
            user_id = str(user.get("user_id") or "")
            subject_ref = (
                f"{subject.get('kind')}:{subject.get('id')}"
                if isinstance(subject, Mapping)
                and subject.get("kind")
                and subject.get("id")
                else f"user:{user_id}"
                if user_id
                else ""
            )
            if not subject_ref:
                continue
            memberships = membership_by_subject.get(subject_ref, [])
            platform_roles = {str(item.get("role") or "") for item in memberships}
            kind = (
                "child"
                if "child" in platform_roles
                else "guest"
                if "guest" in platform_roles
                else "user"
            )
            person = people.setdefault(
                subject_ref,
                {"subject_ref": subject_ref, "kind": kind, "application_access": []},
            )
            person["kind"] = kind
            person["profile"] = profiles.get(user_id, {"metadata_only": True})
            person["memberships"] = memberships
        pending_guests = []
        for invite in directory.get("invites") or ():
            if (
                not isinstance(invite, Mapping)
                or invite.get("kind") != "guest_join_link"
            ):
                continue
            pending_guests.append(
                {
                    "subject_ref": f"invite:{invite.get('invite_id')}",
                    "kind": "guest",
                    "application_access": [],
                    "invite": {
                        key: invite.get(key)
                        for key in (
                            "invite_id",
                            "status",
                            "expires_at",
                            "single_use",
                            "max_sessions",
                        )
                    },
                }
            )
        devices = [
            _redacted_device(item)
            for item in directory.get("devices") or ()
            if isinstance(item, Mapping)
        ]
        device_names = {
            str(item.get("device_id") or ""): str(
                item.get("label") or item.get("device_id") or ""
            )
            for item in devices
            if str(item.get("device_id") or "")
        }
        subject_names = {
            str(item.get("subject_ref") or ""): str(
                _person_projection(item).get("display_label") or ""
            )
            for item in people.values()
            if str(item.get("subject_ref") or "")
        }
        sessions = [
            _redacted_session(item)
            for item in directory.get("sessions") or ()
            if isinstance(item, Mapping)
        ]
        for session in sessions:
            device_id = str(session.get("device_id") or "")
            subject_ref = str(session.get("subject_ref") or "")
            session["device_name"] = device_names.get(device_id) or device_id
            session["subject_display_name"] = (
                subject_names.get(subject_ref)
                or subject_ref.partition(":")[2]
                or subject_ref
            )
        person_values = sorted(
            (_person_projection(item) for item in people.values()),
            key=lambda item: item["subject_ref"],
        )
        pending_guests = [_person_projection(item) for item in pending_guests]
        result = {
            "schema": "adaos.users_access.surface.v1",
            "people": [item for item in person_values if item["kind"] == "user"],
            "guests": [
                *[item for item in person_values if item["kind"] == "guest"],
                *pending_guests,
            ],
            "children": [item for item in person_values if item["kind"] == "child"],
            "subjects": person_values,
            "devices": devices,
            "sessions": sessions,
            "application_access": [item.to_dict() for item in grants],
            "diagnostics": {
                "content_redacted": True,
                "source": "personalization_metadata_and_application_access",
                "fields": [
                    "subject_ref",
                    "grant_id",
                    "roles",
                    "permissions",
                    "permission usage",
                    "decision",
                    "reason_code",
                    "device/session status",
                ],
            },
        }
        if requested is None or "permissions" in requested:
            result["permissions"] = self._permission_usage(grants)
        if requested is None or not requested.isdisjoint({"activity", "activity_page"}):
            audit_limit = max(1, min(int(activity_limit), 200))
            activity_values = self.store.list_application_access_audit(limit=audit_limit + 1)
            result["activity"] = list(activity_values[:audit_limit])
            result["activity_page"] = {
                "limit": audit_limit,
                "has_more": len(activity_values) > audit_limit,
            }
        if requested is None:
            return result
        return {key: value for key, value in result.items() if key in requested or key in {"schema", "diagnostics"}}

    def _permission_usage(self, grants: Sequence[Any]) -> list[dict[str, Any]]:
        """Project current Application permission declarations by permission id."""
        permissions_by_application: dict[str, Counter[str]] = defaultdict(Counter)
        denies_by_application: dict[str, Counter[str]] = defaultdict(Counter)
        for grant in grants:
            if grant.status == "active":
                permissions_by_application[grant.application_id].update(set(grant.permission_ceiling))
                denies_by_application[grant.application_id].update(set(grant.explicit_denies))
        by_permission: dict[str, dict[str, Any]] = {}
        for application in self.store.list_applications():
            channels = (
                self.store.get_channels(application.application_id).get("channels")
                or {}
            )
            release_digest = str(
                channels.get("stable") or channels.get("prerelease") or ""
            )
            if not release_digest:
                releases = self.store.list_releases(application.application_id)
                release_digest = releases[-1].release_digest if releases else ""
            if not release_digest:
                continue
            try:
                release = self.store.get_release_access_declarations(
                    application.application_id, release_digest
                )
            except FileNotFoundError:
                continue
            declarations = [
                *(
                    dict(item.to_dict()) | {"requirement": "required"}
                    for item in release.permission_profile.required
                ),
                *(
                    dict(item.to_dict()) | {"requirement": "optional"}
                    for item in release.permission_profile.optional
                ),
            ]
            permission_counts = permissions_by_application.get(application.application_id, {})
            deny_counts = denies_by_application.get(application.application_id, {})
            for declaration in declarations:
                permission_id = str(declaration.get("id") or "")
                if not permission_id:
                    continue
                entry = by_permission.setdefault(
                    permission_id,
                    {
                        "permission_id": permission_id,
                        "application_count": 0,
                        "active_grant_count": 0,
                        "explicit_deny_count": 0,
                        "applications": [],
                    },
                )
                grant_count = permission_counts.get(permission_id, 0)
                deny_count = deny_counts.get(permission_id, 0)
                entry["application_count"] += 1
                entry["active_grant_count"] += grant_count
                entry["explicit_deny_count"] += deny_count
                entry["applications"].append(
                    {
                        "application_id": application.application_id,
                        "title": str(
                            application.display.get("title")
                            or application.application_id
                        ),
                        "requirement": declaration["requirement"],
                        "purpose": declaration.get("purpose"),
                        "approval_policy": declaration.get("approval_policy"),
                        "active_grant_count": grant_count,
                        "explicit_deny_count": deny_count,
                        "access_enabled": grant_count > 0 and deny_count == 0,
                        "access_mutable": False,
                        "readonly_reason": (
                            "Application permission declarations are immutable release "
                            "contracts; change subject grants from the Application access "
                            "editor."
                        ),
                    }
                )
        for entry in by_permission.values():
            entry["applications"].sort(
                key=lambda item: (item["title"].casefold(), item["application_id"])
            )
            entry["applications_summary"] = ", ".join(
                item["title"] for item in entry["applications"]
            )
        return sorted(by_permission.values(), key=lambda item: item["permission_id"])

    def update_review(
        self,
        application_id: str,
        *,
        old_release_digest: str,
        new_release_digest: str,
    ) -> dict[str, Any]:
        return self._review_release_update(
            application_id, old_release_digest=old_release_digest, new_release_digest=new_release_digest,
        )

    def _review_release_update(
        self,
        application_id: str,
        *,
        old_release_digest: str,
        new_release_digest: str,
        new: ReleaseAccessDeclarations | None = None,
    ) -> dict[str, Any]:
        if old_release_digest == new_release_digest:
            old = new = new or self.store.get_release_access_declarations(application_id, new_release_digest)
        else:
            old = self.store.get_release_access_declarations(application_id, old_release_digest)
            if new is None:
                new = self.store.get_release_access_declarations(application_id, new_release_digest)
        assignments: dict[str, list[str]] = {}
        for grant in self.store.list_application_access_grants(application_id):
            for role in grant.application_roles:
                assignments.setdefault(role, []).append(grant.subject_ref)
        diff = classify_access_profile_diff(
            old.permission_profile,
            new.permission_profile,
            old_roles=old.application_roles,
            new_roles=new.application_roles,
            existing_role_assignments=assignments,
        )
        permission_changes = diff["permission_changes"]
        role_changes = diff["role_changes"]
        review_required = access_profile_update_requires_review(diff)
        result = {
            **diff,
            "review_required": review_required,
            "auto_update_allowed": not review_required,
        }
        self.store.append_application_access_audit(
            {
                "occurred_at": utc_now(),
                "action": "update_review",
                "application_id": application_id,
                "subject_ref": f"application:{application_id}",
                "old_release_digest": old_release_digest,
                "new_release_digest": new_release_digest,
                "review_required": review_required,
                "decision": "update_blocked" if review_required else "update_allowed",
                "permission_changes": permission_changes,
                "role_changes": role_changes,
                "affected_users": role_changes.get("affected_users") or {},
                "reviewed_permission_profile_digest": new.permission_profile.digest,
            }
        )
        return result

    def permission_profiler(
        self,
        application_id: str,
        *,
        release_digest: str,
        observed_capabilities: Iterable[str] = (),
        inferred_capabilities: Iterable[str] = (),
        previous_release_digest: str | None = None,
        candidate_release: ApplicationRelease | None = None,
    ) -> dict[str, Any]:
        if candidate_release is None:
            declarations = self.store.get_release_access_declarations(application_id, release_digest)
        else:
            candidate = self._verification_release(application_id, release_digest, candidate_release=candidate_release)
            declarations = ReleaseAccessDeclarations.from_release(candidate)
        declared = set(declarations.permission_profile.flat_permissions)
        observed = {
            str(item).strip().lower()
            for item in observed_capabilities
            if str(item).strip()
        }
        inferred = {
            str(item).strip().lower()
            for item in inferred_capabilities
            if str(item).strip()
        }
        used = observed | inferred
        role_matrix = []
        for role in declarations.application_roles:
            compatible = {
                kind: kind in role.assignable_to
                and not (
                    kind == "guest"
                    and (
                        role.sensitive
                        or any(
                            is_high_risk_permission(item)
                            for item in role.requires_permissions
                        )
                    )
                )
                for kind in ("owner", "member", "child", "guest")
            }
            role_matrix.append({"role": role.to_dict(), "compatible": compatible})
        preview_modes = {
            kind: [
                item["role"]["id"]
                for item in role_matrix
                if item["compatible"].get(kind)
            ]
            for kind in ("owner", "member", "child", "guest")
        }
        preview_modes["custom"] = [item.role_id for item in declarations.application_roles]
        role_diff = None
        if previous_release_digest:
            role_diff = self._review_release_update(
                application_id,
                old_release_digest=previous_release_digest,
                new_release_digest=release_digest,
                new=declarations if candidate_release is None else None,
            )
        return {
            "schema": "adaos.builder.application_permission_profile.v1",
            "application_id": application_id,
            "release_digest": release_digest,
            "permission_profile_digest": declarations.permission_profile.digest,
            "declared": sorted(declared),
            "statically_inferred": sorted(inferred),
            "observed": sorted(observed),
            "undeclared_observed": sorted(used - declared),
            "undeclared_high_risk": sorted(
                item for item in used - declared if is_high_risk_permission(item)
            ),
            "unused": sorted(declared - used),
            "role_matrix": role_matrix,
            "preview_modes": preview_modes,
            "role_diff": role_diff,
            "verification_inputs": {
                "observed_capabilities": sorted(observed),
                "inferred_capabilities": sorted(inferred),
                "access_matrix_required": bool(declarations.application_roles),
            },
        }

    def export_snapshot(self, application_id: str) -> dict[str, Any]:
        grants = [
            item.to_dict()
            for item in self.store.list_application_access_grants(application_id)
        ]
        accounts = self.connected_accounts(application_id)
        payload = {
            "schema": "adaos.application.access_snapshot.v1",
            "application_id": application_id,
            "grants": grants,
            "connected_accounts": accounts,
            "exported_at": utc_now(),
        }
        return {**payload, "snapshot_digest": canonical_payload_digest(payload)}

    def import_snapshot(
        self,
        value: Mapping[str, Any],
        *,
        issuer_ref: str,
        apply: bool = False,
    ) -> dict[str, Any]:
        payload = dict(value)
        supplied_digest = str(payload.pop("snapshot_digest", ""))
        if payload.get("schema") != "adaos.application.access_snapshot.v1":
            raise ApplicationAccessError("unsupported Application access snapshot")
        if supplied_digest != canonical_payload_digest(payload):
            raise ApplicationAccessError("Application access snapshot digest mismatch")
        application_id = str(payload.get("application_id") or "")
        planned: list[dict[str, Any]] = []
        for raw in payload.get("grants") or ():
            grant = ApplicationAccessGrant.from_mapping(raw)
            if grant.application_id != application_id:
                raise ApplicationAccessError(
                    "snapshot grant belongs to another Application"
                )
            if grant.status != "active":
                continue
            planned.append(grant.to_dict())
            if apply:
                release = next(
                    item
                    for item in self.store.list_releases(application_id)
                    if item.permission_profile.digest
                    == grant.reviewed_permission_profile_digest
                )
                self.access.grant_access(
                    application_id,
                    release_digest=release.release_digest,
                    subject_ref=grant.subject_ref,
                    application_roles=grant.application_roles,
                    issuer_ref=issuer_ref,
                    idempotency_key=f"snapshot:{supplied_digest}:{grant.subject_ref}",
                    permission_ceiling=grant.permission_ceiling,
                    explicit_denies=grant.explicit_denies,
                    constraints=grant.constraints,
                    expires_at=grant.expires_at,
                )
        return {
            "valid": True,
            "applied": apply,
            "application_id": application_id,
            "planned_grants": planned,
        }

    def privacy_badges(
        self, application_id: str, *, release_digest: str
    ) -> list[dict[str, Any]]:
        report = self.privacy_report(application_id, release_digest=release_digest)
        release = self.store.get_release(application_id, release_digest)
        anomalies = self._anomalies_from_report(
            release, report, self.store.list_application_access_grants(application_id)
        )
        return self._privacy_badges_from_report(report, anomalies)

    @staticmethod
    def _privacy_badges_from_report(report, anomalies) -> list[dict[str, Any]]:
        labels = report["declared"]["privacy_labels"]
        badges = [
            {
                "id": "local_data",
                "status": "warning" if labels.get("sent_off_device") else "passed",
            },
            {
                "id": "tracking",
                "status": "warning" if labels.get("tracking") else "passed",
            },
            {
                "id": "user_linked",
                "status": "disclosed"
                if labels.get("linked_to_user")
                else "not_collected",
            },
            {
                "id": "observed_matches_declared",
                "status": "failed"
                if anomalies
                else "passed",
            },
        ]
        return badges

    def save_verification_report(
        self, report: ApplicationVerificationReport
    ) -> dict[str, Any]:
        path = self._document_path(
            "verification_reports",
            "\0".join(
                (
                    report.application_id,
                    report.release_digest,
                    report.release_scope,
                    str(report.report_digest or report.computed_digest()),
                )
            ),
        )
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            if path.is_file():
                existing = ApplicationVerificationReport.from_mapping(_read(path))
                if existing != report:
                    raise ApplicationAccessError(
                        "immutable Application verification report differs"
                    )
            else:
                atomic_write_json(path, report.to_dict())
        return report.to_dict()

    def list_verification_reports(
        self, application_id: str | None = None
    ) -> list[dict[str, Any]]:
        parent = self.store.root / "verification_reports"
        values = (
            [_read(path) for path in parent.glob("*.json")] if parent.is_dir() else []
        )
        # Validate only the requested Application's reports. Expanding every
        # other release's checks is neither required nor a safe dependency for
        # one panel. An unfiltered operator read still validates everything.
        reports = [
            ApplicationVerificationReport.from_mapping(value).to_dict()
            for value in values
            if not application_id or value.get("application_id") == application_id
        ]
        return [
            item
            for item in sorted(
                reports,
                key=lambda value: str(value.get("created_at") or ""),
                reverse=True,
            )
            if not application_id or item.get("application_id") == application_id
        ]

    def read_verification_report(self, application_id: str, release_digest: str, scope: str, digest: str) -> ApplicationVerificationReport:
        key = "\0".join((application_id, release_digest, scope, digest))
        report = ApplicationVerificationReport.from_mapping(_read(self._document_path("verification_reports", key)))
        if (report.application_id, report.release_digest, report.release_scope, report.computed_digest()) != (application_id, release_digest, scope, digest):
            raise ApplicationAccessError("verification receipt differs from the selected release and scope")
        return report

    def admit_release_stage(
        self,
        application_id: str,
        *,
        release_digest: str,
        stage: str,
        candidate_release: ApplicationRelease | None = None,
    ) -> dict[str, Any]:
        """Require a matching passed report for access-aware release movement."""

        required_scope = str(stage or "").strip().lower()
        allowed_scopes = {
            "trial": {"trial", "publication"},
            "prerelease": {"publication"},
            "publication": {"publication"},
            "stable": {"publication"},
        }
        if required_scope not in allowed_scopes:
            raise ApplicationAccessError("unsupported Application release stage")
        release = self._verification_release(
            application_id,
            release_digest,
            candidate_release=candidate_release,
        )
        composition = release.project_release.composition_lock
        if composition is None or composition.permission_profile is None:
            return {
                "required": False,
                "admitted": True,
                "reason": "legacy_application_contract",
            }
        candidates = []
        for payload in self.list_verification_reports(application_id):
            if payload.get("release_digest") != release_digest:
                continue
            report = ApplicationVerificationReport.from_mapping(payload)
            if report.release_scope not in allowed_scopes[required_scope]:
                continue
            if report.permission_profile_digest != release.permission_profile.digest:
                continue
            candidates.append(report)
        passed = [item for item in candidates if item.overall == "passed"]
        if not passed:
            raise ApplicationAccessError(
                f"passed Application Final Verification for {required_scope} is required"
            )
        selected = sorted(passed, key=lambda item: item.created_at, reverse=True)[0]
        return {
            "required": True,
            "admitted": True,
            "stage": required_scope,
            "report_digest": selected.report_digest,
            "release_scope": selected.release_scope,
            "permission_profile_digest": selected.permission_profile_digest,
        }

    def promote_trial_verification_for_publication(
        self,
        application_id: str,
        *,
        release_digest: str,
        publication_evidence: str,
        actor_ref: str,
        candidate_release: ApplicationRelease | None = None,
    ) -> dict[str, Any]:
        """Bind an exact, reviewed Trial runtime to publication verification.

        Automation evidence admits the immutable release to Trial. Publication
        additionally needs evidence that this exact release was materialized
        and reviewed in its production Webspace. The caller owns validation of
        that runtime evidence; this method preserves the already-passed access
        checks and adds the distinct publication attestation.
        """

        evidence_ref = str(publication_evidence or "").strip()
        if not evidence_ref.startswith("release:"):
            raise ApplicationAccessError(
                "publication verification requires exact Trial release evidence"
            )
        reviewer = str(actor_ref or "").strip()
        if not reviewer:
            raise ApplicationAccessError(
                "publication verification requires an accountable reviewer"
            )
        release = self._verification_release(
            application_id,
            release_digest,
            candidate_release=candidate_release,
        )
        profile = release.project_release.composition_lock
        if profile is None or profile.permission_profile is None:
            return {
                "required": False,
                "publication_allowed": True,
                "reason": "legacy_application_contract",
            }

        reports = [
            ApplicationVerificationReport.from_mapping(payload)
            for payload in self.list_verification_reports(application_id)
            if payload.get("release_digest") == release_digest
        ]
        existing = [
            report
            for report in reports
            if report.release_scope == "publication"
            and report.permission_profile_digest == release.permission_profile.digest
            and report.overall == "passed"
        ]
        if existing:
            selected = sorted(existing, key=lambda item: item.created_at, reverse=True)[0]
            return {
                "required": True,
                "publication_allowed": True,
                "report": selected.to_dict(),
                "promoted": False,
            }

        trials = [
            report
            for report in reports
            if report.release_scope == "trial"
            and report.permission_profile_digest == release.permission_profile.digest
            and report.overall == "passed"
        ]
        if not trials:
            raise ApplicationAccessError(
                "passed Application Final Verification for the exact Trial is required"
            )
        trial = sorted(trials, key=lambda item: item.created_at, reverse=True)[0]
        checks = {
            item.check_id: item
            for item in trial.checks
        }
        checks["regression.publication_profile"] = VerificationCheck(
            "regression.publication_profile",
            "hard_gate",
            "passed",
            evidence=evidence_ref,
            message="Exact Trial runtime and release review evidence recorded.",
            actor_ref=reviewer,
        )
        checks["release.scope"] = VerificationCheck(
            "release.scope",
            "attestation",
            "passed",
            evidence=evidence_ref,
            message="Verification scope: publication.",
            actor_ref=reviewer,
        )
        checks["trial.runtime_review"] = VerificationCheck(
            "trial.runtime_review",
            "hard_gate",
            "passed",
            evidence=evidence_ref,
            message="The exact immutable Trial was healthy and explicitly accepted.",
            actor_ref=reviewer,
        )
        promoted = replace(
            trial,
            checks=tuple(checks.values()),
            release_scope="publication",
            created_at=_verification_now(),
            report_digest=None,
        ).seal()
        saved = self.save_verification_report(promoted)
        return {
            "required": True,
            "publication_allowed": promoted.overall == "passed",
            "report": saved,
            "promoted": True,
        }

    def final_verification(
        self,
        application_id: str,
        *,
        release_digest: str,
        source_commit: str,
        observed_capabilities: Iterable[str],
        inferred_capabilities: Iterable[str],
        regression_evidence: Iterable[str],
        access_matrix_evidence: Iterable[str],
        pending_action_evidence: Iterable[str],
        audit_evidence: Iterable[str],
        disclosure_evidence: Iterable[str],
        redaction_evidence: Iterable[str],
        release_scope: str = "candidate",
        actor_ref: str = "system:builder",
        candidate_release: ApplicationRelease | None = None,
    ) -> dict[str, Any]:
        release = self._verification_release(
            application_id,
            release_digest,
            candidate_release=candidate_release,
        )
        disclosure_refs = tuple(
            str(item).strip() for item in disclosure_evidence if str(item).strip()
        )
        redaction_refs = tuple(
            str(item).strip() for item in redaction_evidence if str(item).strip()
        )
        regression_refs = tuple(
            str(item).strip() for item in regression_evidence if str(item).strip()
        )
        publication_regression = any(
            item.startswith(("release:", "suite:release", "skip:bounded:"))
            for item in regression_refs
        )
        base = build_application_verification_report(
            application_id=application_id,
            release_digest=release_digest,
            source_commit=source_commit,
            profile=release.permission_profile,
            roles=release.application_roles,
            observed_capabilities=observed_capabilities,
            inferred_capabilities=inferred_capabilities,
            regression_evidence=regression_evidence,
            access_matrix_evidence=access_matrix_evidence,
            pending_action_fallbacks=pending_action_evidence,
            audit_evidence=audit_evidence,
        )
        base = replace(
            base,
            created_at=_verification_now(),
            report_digest=None,
        ).seal()
        extra = (
            VerificationCheck(
                "disclosures.external_effects",
                "hard_gate",
                "passed" if disclosure_refs else "inconclusive",
                evidence=disclosure_refs[0] if disclosure_refs else None,
                message="External effects disclosure evidence recorded."
                if disclosure_refs
                else "Disclosure evidence is required.",
            ),
            VerificationCheck(
                "secrets.redaction",
                "hard_gate",
                "passed" if redaction_refs else "inconclusive",
                evidence=redaction_refs[0] if redaction_refs else None,
                message="Secret redaction evidence recorded."
                if redaction_refs
                else "Secret redaction evidence is required.",
            ),
            VerificationCheck(
                "release.scope",
                "attestation",
                "passed",
                message=f"Verification scope: {release_scope}.",
                actor_ref=actor_ref,
            ),
            VerificationCheck(
                "permissions.flat_compatibility",
                "hard_gate",
                "passed"
                if tuple(release.project_release.permissions)
                == tuple(release.permission_profile.flat_permissions)
                else "failed",
                message="Flat permission compatibility projection matches the structured profile.",
            ),
            VerificationCheck(
                "regression.publication_profile",
                "hard_gate",
                "passed"
                if release_scope != "publication" or publication_regression
                else "inconclusive",
                evidence=(regression_refs[0] if publication_regression else None),
                message=(
                    "Publication release test profile or bounded skip is recorded."
                    if release_scope != "publication" or publication_regression
                    else "Publication requires release: or suite:release evidence, or skip:bounded:<reason>."
                ),
            ),
        )
        report = replace(
            base,
            checks=base.checks + extra,
            release_scope=release_scope,
            report_digest=None,
        ).seal()
        statement = {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [
                {
                    "name": application_id,
                    "digest": {"sha256": release_digest.removeprefix("sha256:")},
                }
            ],
            "predicateType": "https://adaos.dev/attestations/application-verification/v1",
            "predicate": {
                "report_digest": report.report_digest,
                "permission_profile_digest": report.permission_profile_digest,
                "observed_capabilities_digest": report.observed_capabilities_digest,
                "overall": report.overall,
                "source_commit": source_commit,
                "release_scope": release_scope,
            },
        }
        saved = self.save_verification_report(report)
        bundle = {
            "schema": "adaos.application.release_evidence_bundle.v1",
            "application_id": application_id,
            "release_digest": release_digest,
            "permission_profile_digest": report.permission_profile_digest,
            "observed_capabilities_digest": report.observed_capabilities_digest,
            "release_scope": release_scope,
            "source_commit": source_commit,
            "report_digest": report.report_digest,
            "overall": report.overall,
            "evidence_refs": sorted(
                {
                    *regression_refs,
                    *(
                        str(item).strip()
                        for item in access_matrix_evidence
                        if str(item).strip()
                    ),
                    *(
                        str(item).strip()
                        for item in pending_action_evidence
                        if str(item).strip()
                    ),
                    *(
                        str(item).strip()
                        for item in audit_evidence
                        if str(item).strip()
                    ),
                    *disclosure_refs,
                    *redaction_refs,
                }
            ),
            "attestation_statement_digest": canonical_payload_digest(statement),
        }
        return {
            "report": saved,
            "checklist": sorted(
                saved["checks"],
                key=lambda item: (
                    item["result"] not in {"failed", "inconclusive"},
                    item["id"],
                ),
            ),
            "publication_allowed": report.overall == "passed",
            "attestation": {
                **statement,
                "statement_digest": canonical_payload_digest(statement),
            },
            "evidence_bundle": {
                **bundle,
                "bundle_digest": canonical_payload_digest(bundle),
            },
            "ci_status": "passed" if report.overall == "passed" else "failed",
        }

    def apply_pending_action_response(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Apply one authoritative Pending Action response to its access grant."""

        action = payload.get("pending_action")
        action = dict(action) if isinstance(action, Mapping) else {}
        response = payload.get("response")
        response = dict(response) if isinstance(response, Mapping) else {}
        domain = payload.get("domain_ref")
        domain = (
            dict(domain)
            if isinstance(domain, Mapping)
            else dict(action.get("domain_ref") or {})
        )
        pending_action_id = str(
            payload.get("pending_action_id") or action.get("id") or ""
        ).strip()
        if action.get("kind") != "application.access.revoke":
            raise ApplicationAccessError(
                "unsupported Application access Pending Action"
            )
        if pending_action_id != str(action.get("id") or "").strip():
            raise ApplicationAccessError(
                "Application access Pending Action identity mismatch"
            )
        response_action_id = str(
            payload.get("response_action_id")
            or response.get("response_action_id")
            or ""
        ).strip()
        if response_action_id not in {"approve", "refuse", "postpone"}:
            raise ApplicationAccessError("unsupported Application access response")
        grant_id = str(domain.get("grant_id") or "").strip()
        expected_revision = int(domain.get("expected_revision") or 0)
        if not grant_id or expected_revision < 1:
            raise ApplicationAccessError(
                "Application access response is missing grant revision"
            )
        grant = self.store.get_application_access_grant(grant_id)
        if grant.application_id != str(domain.get("application_id") or "").strip():
            raise ApplicationAccessError("Application access response grant mismatch")
        if grant.subject_ref != str(domain.get("subject_ref") or "").strip():
            raise ApplicationAccessError("Application access response subject mismatch")
        if (
            grant.reviewed_permission_profile_digest
            != str(domain.get("reviewed_permission_profile_digest") or "").strip()
        ):
            raise ApplicationAccessError(
                "Application access response permission profile mismatch"
            )
        responder = response.get("responder")
        responder = dict(responder) if isinstance(responder, Mapping) else {}
        responder_type = str(responder.get("type") or "user").strip()
        responder_id = next(
            (
                str(responder.get(key) or "").strip()
                for key in ("user_id", "session_id", "system_id", "instance_id", "id")
                if str(responder.get(key) or "").strip()
            ),
            "unknown",
        )
        issuer_ref = str(responder.get("ref") or "").strip() or (
            f"{responder_type}:{responder_id}"
        )
        audit = self.store.append_application_access_audit(
            {
                "action": "pending_action_response",
                "application_id": grant.application_id,
                "subject_ref": grant.subject_ref,
                "grant_id": grant.grant_id,
                "pending_action_id": pending_action_id,
                "response_action_id": response_action_id,
                "issuer_ref": issuer_ref,
                "expected_revision": expected_revision,
                "reviewed_permission_profile_digest": grant.reviewed_permission_profile_digest,
            }
        )
        if response_action_id != "approve":
            return {"applied": False, "grant": grant.to_dict(), "audit": audit}
        revoked = self.access.revoke_access(
            grant_id,
            issuer_ref=issuer_ref,
            expected_revision=expected_revision,
        )
        return {"applied": True, "grant": revoked.to_dict(), "audit": audit}

    @staticmethod
    def surface_contract() -> dict[str, Any]:
        return {
            "schema": "adaos.application.access_ui_contract.v1",
            "applications_tabs": [
                "permissions",
                "access",
                "roles",
                "connected_accounts",
                "release_readiness",
                "activity",
            ],
            "users_access_tabs": [
                "people",
                "guests",
                "children",
                "devices",
                "sessions",
                "application_access",
                "activity",
            ],
            "commands": [
                "assign_role",
                "change_role",
                "revoke_access",
                "simulate_policy",
                "export_snapshot",
                "import_snapshot",
            ],
            "responsive": {"compact": "single_column", "wide": "master_detail"},
            "keyboard": {
                "tabs": ["ArrowLeft", "ArrowRight"],
                "activate": ["Enter", "Space"],
                "close": ["Escape"],
            },
            "locales": ["en", "ru"],
            "embedded_role_management": {"writes": "platform_api_only"},
        }


@subscribe("application.access.conversation")
async def _on_application_access_conversation(evt: Any) -> None:
    payload = getattr(evt, "payload", None)
    if not isinstance(payload, Mapping):
        return
    try:
        ctx: AgentContext = get_ctx()
        state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
        from .runtime import get_application_service

        management = ApplicationAccessManagementService(get_application_service(state))
        await asyncio.to_thread(management.apply_pending_action_response, dict(payload))
    except Exception:
        _log.warning(
            "failed to apply Application access Pending Action response", exc_info=True
        )


__all__ = ["ApplicationAccessManagementService", "ROLE_TEMPLATES"]
