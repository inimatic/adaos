"""Node-independent Home Application choices from subnet installation facts."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone
import re
import time
from typing import Iterable, Mapping, TYPE_CHECKING

from adaos.services.agent_context import get_ctx
from adaos.services.applications import get_application_service

if TYPE_CHECKING:
    from adaos.domain.application import ApplicationInstallation, ApplicationRelease, RuntimeSelection, SelectedRuntimeEdition
    from adaos.domain.application_access import ApplicationAccessGrant
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.desktop_access import DesktopAccessService, DesktopNavigationAccess, DesktopPrincipal
    from adaos.services.workspaces.index import WebspaceManifest


_CORE_DESKTOP_HOME = {'application_id': 'core:desktop', 'title': 'Desktop', 'scenario_id': 'web_desktop'}


def _application_state_dir(ctx) -> Path:
    authority = getattr(ctx, 'authority_context', None) or ctx
    return Path(getattr(ctx, 'authority_state_dir', None) or authority.paths.state_dir())


def _home_application_store() -> ApplicationStore:
    return get_application_service(_application_state_dir(get_ctx())).store


def _home_application_entry(store: ApplicationStore, installation: ApplicationInstallation) -> dict | None:
    from adaos.services.applications.presentation import HOME_INSTALLATION_STATUSES, installed_home_entry
    from adaos.services.applications.store import ApplicationStoreError

    if installation.status not in HOME_INSTALLATION_STATUSES:
        return None
    try:
        app = store.get_application(installation.application_id)
        release = store.get_verified_release_projection(
            app.application_id, installation.installed_release_digest, include_components=True,
        )
    except (FileNotFoundError, ApplicationStoreError, ValueError):
        return None
    return installed_home_entry(app.application_id, app.display.get('title') or app.slug, app.entrypoints, release)


def home_applications() -> list[dict]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    ctx = get_ctx()
    owner = getattr(ctx, 'authority_context', None) or ctx
    navigation = ApplicationRegistryProjection(_application_state_dir(ctx)).navigation
    items = [_CORE_DESKTOP_HOME.copy()]
    prepared = navigation.home_application_catalog()
    if prepared is not None:
        return [*items, *prepared]
    if getattr(owner, 'application_registry_profile_required', False):
        raise NavigationProjectionUnavailable('home_application_catalog_preparing')

    store = _home_application_store()
    for installation in sorted(store.list_installations(), key=lambda item: item.application_id):
        entry = _home_application_entry(store, installation)
        if entry is not None:
            items.append(entry)
    return items


def resolve_home_application(application_id: str) -> dict:
    from adaos.services.applications.store import ApplicationStoreError

    if application_id == _CORE_DESKTOP_HOME['application_id']:
        return _CORE_DESKTOP_HOME.copy()
    store = _home_application_store()
    try:
        installation = store.get_installation(application_id)
    except (FileNotFoundError, ApplicationStoreError, ValueError) as exc:
        raise ValueError('home_application_unavailable') from exc
    entry = _home_application_entry(store, installation)
    if entry is not None:
        return entry
    raise ValueError('home_application_unavailable')


def application_launcher_access_allowed(
    store, release, principal, policy, webspace_id: str, *, require_addressed: bool = False,
    current_grants: tuple[ApplicationAccessGrant, ...] | None = None,
) -> bool:
    """Observe existing Application grants; pinning never creates access."""
    subjects = policy._subjects(principal)
    if policy.access.owner in subjects:
        return True
    return _application_launcher_scope_allows(
        store, release, subjects, _desktop_launcher_actor_chain(policy, principal, webspace_id),
        require_addressed=require_addressed, current_grants=current_grants,
    )


def _desktop_launcher_actor_chain(policy: DesktopAccessService, principal: DesktopPrincipal,
                                  webspace_id: str) -> dict[str, str]:
    session = policy.access.store.get_session(principal.session_id or '') or {}
    return {'webspace_id': webspace_id, 'session_ref': 'session:' + principal.session_id if principal.session_id else '',
            'device_ref': 'device:' + str(session['device_id']) if session.get('device_id') else ''}


def _application_launcher_scope_allows(
    store: ApplicationStore, release: ApplicationRelease, subjects: tuple[SubjectRef, ...],
    chain: Mapping[str, str], *, require_addressed: bool,
    current_grants: tuple[ApplicationAccessGrant, ...] | None,
) -> bool:
    from adaos.domain.application_access import evaluate_application_access
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    profile = release.permission_profile
    roles = release.application_roles

    def permits(grants):
        for grant in grants:
            if grant.status != 'active' or grant.reviewed_permission_profile_digest != profile.digest:
                continue
            if grant.expires_at and datetime.fromisoformat(grant.expires_at.replace('Z', '+00:00')) <= datetime.now(timezone.utc):
                continue
            capabilities = {capability for role in roles if role.role_id in grant.application_roles for capability in role.grants}
            if not roles:
                capabilities = {'application.open'}
            for capability in capabilities:
                for permission in set(grant.permission_ceiling) - set(grant.explicit_denies):
                    decision = evaluate_application_access(profile=profile, roles=roles, grant=grant,
                        permission_id=permission, app_capability=capability, actor_chain=chain,
                        component_capabilities=profile.flat_permissions)
                    if decision.decision == 'allow':
                        return True
        return False

    if current_grants is not None:
        scoped_subjects = {subject.ref() for subject in subjects}
        return permits(grant for grant in current_grants if grant.application_id == release.application_id
                       and grant.subject_ref in scoped_subjects)
    if require_addressed and len(subjects) > 1:
        try:
            return permits(store.list_application_access_grants(
                release.application_id, subject_refs=tuple(subject.ref() for subject in subjects),
                require_addressed=True,
            ))
        except NavigationProjectionUnavailable:
            # Preserve the ordinary subject order if one of the scoped
            # relations is changing. Each fallback remains an addressed read.
            pass
    return any(permits(store.list_application_access_grants(release.application_id, subject_ref=subject.ref(),
               **({"require_addressed": True} if require_addressed else {}))) for subject in subjects)


def _read_application_navigation_release(store: ApplicationStore, application_id: str, release_digest: str) -> ApplicationRelease:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.policy.caller import CallerAccessDenied

    try:
        release, _ = store._verified_release_record(application_id, release_digest)
        return release
    except (NavigationProjectionUnavailable, ApplicationStoreError, OSError, ValueError) as exc:
        raise CallerAccessDenied("desktop_application_unavailable") from exc


def _require_application_navigation_grant(
    store: ApplicationStore, release: ApplicationRelease, webspace_id: str,
    policy: DesktopAccessService, current: DesktopNavigationAccess,
) -> None:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.policy.caller import CallerAccessDenied

    try:
        allowed = application_launcher_access_allowed(
            store, release, current.principal, policy, webspace_id, require_addressed=True,
        )
    except (NavigationProjectionUnavailable, ApplicationStoreError, OSError, ValueError) as exc:
        raise CallerAccessDenied("desktop_application_unavailable") from exc
    if not allowed:
        raise CallerAccessDenied("desktop_application_unavailable")


def require_desktop_navigation_policy(
    webspace_id: str, principal: DesktopPrincipal, *,
    administer: bool | None = None,
    application_id: str | None = None,
    release_digest: str | None = None,
    bound: DesktopNavigationAccess | None = None,
    timing_sink: dict[str, float] | None = None,
) -> DesktopNavigationAccess:
    """Observe existing Desktop/Application policy, not Workspace existence.

    The retained binding identifies the original authenticated actor and
    effective subjects, not an allow token. Caller/body identities are not
    inputs to this owner-side check. Native placement/release admission and
    skill execution permission remain separate checks.
    """
    from adaos.services.applications.read_observation import collect_read_timings
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.policy.caller import CallerAccessDenied

    def finish_phase(name: str, started: float) -> float:
        now = time.perf_counter()
        if timing_sink is not None:
            timing_sink[f"desktop_access.{name}"] = round((now - started) * 1000, 3)
        return now

    if bound is not None and (bound.principal != principal or (administer is not None and administer != bound.administer)):
        raise CallerAccessDenied("desktop_access_denied")
    administer = bound.administer if bound is not None else bool(administer)
    phase = time.perf_counter()
    policy = DesktopAccessService()
    phase = finish_phase("authority_context", phase)
    with policy.access.read_batch():
        phase = finish_phase("committed_facts", phase)
        try:
            current = policy.require_navigation(principal, webspace_id, administer=administer,
                                                expected_subjects=bound.subjects if bound is not None else None)
        finally:
            phase = finish_phase("desktop_grant", phase)
        if bool(application_id) != bool(release_digest):
            raise CallerAccessDenied("desktop_application_unavailable")
        if application_id and release_digest and policy.access.owner not in current.subjects:
            store = ApplicationStore(_application_state_dir(get_ctx()))
            try:
                release = _read_application_navigation_release(store, application_id, release_digest)
            finally:
                phase = finish_phase("release_record", phase)
            try:
                with collect_read_timings(timing_sink, prefix="desktop_access.application_grant"):
                    _require_application_navigation_grant(store, release, webspace_id, policy, current)
            finally:
                finish_phase("application_grant", phase)
    return bound or current


def observe_desktop_navigation_applications(
    webspace_id: str, principal: DesktopPrincipal, addresses: Iterable[tuple[str, str]], *,
    bound: DesktopNavigationAccess | None = None,
) -> tuple[DesktopNavigationAccess, frozenset[tuple[str, str]]]:
    """Check a group of exact releases against one current Desktop observation."""
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStore, ApplicationStoreError
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.policy.caller import CallerAccessDenied

    if bound is not None and (bound.principal != principal or bound.administer):
        raise CallerAccessDenied("desktop_access_denied")
    policy = DesktopAccessService()
    with policy.access.read_batch():
        current = policy.require_navigation(principal, webspace_id, administer=False,
                                            expected_subjects=bound.subjects if bound is not None else None)
        requested = tuple((application_id, release_digest) for application_id, release_digest in dict.fromkeys(addresses)
                          if application_id and release_digest)
        if not requested or policy.access.owner in current.subjects:
            return current, frozenset(requested)
        store = ApplicationStore(_application_state_dir(get_ctx()))
        releases = {}
        for application_id, release_digest in requested:
            try:
                releases[(application_id, release_digest)] = _read_application_navigation_release(
                    store, application_id, release_digest,
                )
            except CallerAccessDenied:
                continue
        if not releases:
            return current, frozenset()
        application_ids = tuple(dict.fromkeys(application_id for application_id, _ in releases))
        subject_refs = tuple(subject.ref() for subject in current.subjects)
        try:
            grants = store.addressed_application_access_grants_by_application(application_ids, subject_refs)
        except NavigationProjectionUnavailable:
            grants = {}
        # All release decisions below use this observation's Desktop scope.
        # Refresh the session clock after native reads and before disclosure.
        try:
            subjects = policy._subjects(principal)
        except CallerAccessDenied:
            return current, frozenset()
        if subjects != current.subjects:
            return current, frozenset()
        chain = _desktop_launcher_actor_chain(policy, principal, webspace_id)
        allowed = set()
        for address, release in releases.items():
            try:
                if _application_launcher_scope_allows(store, release, subjects, chain, require_addressed=True,
                                                       current_grants=grants.get(release.application_id)):
                    allowed.add(address)
            except (NavigationProjectionUnavailable, ApplicationStoreError, OSError, ValueError):
                continue
        if allowed and len(releases) > 1:
            try:
                if policy._subjects(principal) != subjects:
                    return current, frozenset()
            except CallerAccessDenied:
                return current, frozenset()
    return current, frozenset(allowed)


def require_desktop_navigation_access(
    webspace_id: str, principal: DesktopPrincipal, *, administer: bool | None = None,
    application_id: str | None = None, release_digest: str | None = None,
    bound: DesktopNavigationAccess | None = None,
    workspace_kind_sink: list[str | None] | None = None,
) -> DesktopNavigationAccess:
    """Observe current policy and the requested native Workspace facts."""
    import sqlite3
    from adaos.services.personalization_access import PersonalizationAccessError
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces.index import get_workspace_kind, workspace_exists

    binding = require_desktop_navigation_policy(
        webspace_id, principal, administer=administer, application_id=application_id,
        release_digest=release_digest, bound=bound,
    )
    # The Workspace catalog has its own owner/lock hierarchy. Never carry the
    # access-facts transaction across that separate owner observation.
    try:
        kind = get_workspace_kind(webspace_id) if workspace_kind_sink is not None else None
        present = kind is not None or workspace_exists(webspace_id)
    except (sqlite3.Error, OSError) as exc:
        raise PersonalizationAccessError("workspace_catalog_unavailable") from exc
    if not present:
        raise CallerAccessDenied("desktop_access_denied")
    if workspace_kind_sink is not None:
        workspace_kind_sink.append(kind)
    return binding


class DesktopPinChoicesUnavailable(RuntimeError):
    """The current choice observation failed before any pin effect."""

    def __init__(self, reason_code: str):
        self.reason_code = (reason_code if re.fullmatch(r"[a-z][a-z0-9_]{1,95}", reason_code)
                            else "desktop_pin_native_fact_unavailable")
        super().__init__(self.reason_code)


@dataclass(frozen=True, slots=True)
class _PinCandidateObservation:
    release: ApplicationRelease
    selected: RuntimeSelection | SelectedRuntimeEdition | None


@dataclass(frozen=True, slots=True)
class _DesktopPinObservation:
    choices: tuple[dict, ...]
    candidates: tuple[_PinCandidateObservation, ...]
    state_dir: Path
    prepared_cut: str | None
    application_id: str | None = None


def _current_launcher_cut(observation: _DesktopPinObservation, webspace_id: str) -> None:
    if observation.prepared_cut is None:
        return
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    try:
        current = ApplicationRegistryProjection(observation.state_dir).navigation.desktop_catalog_cut(
            space='workspace', application_id=observation.application_id, webspace_id=webspace_id,
        )
    except NavigationProjectionUnavailable as exc:
        raise DesktopPinChoicesUnavailable(exc.reason_code) from exc
    if current != observation.prepared_cut:
        raise DesktopPinChoicesUnavailable('desktop_pin_basis_changed')


def _require_current_pin_effect(observation: _DesktopPinObservation, principal, policy, webspace_id: str, *,
                                update_icon_order: bool = False):
    """Re-observe current edit and per-Application access before presentation writes."""
    from adaos.services.applications.lifecycle import observe_runtime_admission, trial_launcher_blocker
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.policy.caller import CallerAccessDenied

    store = get_application_service(observation.state_dir).store
    try:
        with policy.access.read_batch():
            policy.require(principal, webspace_id, capability='desktop.applications.pin')
            if update_icon_order:
                policy.require(principal, webspace_id, capability='desktop.layout.reorder')
            row = policy.require_attachment_manifest(principal, webspace_id)
            for candidate in observation.candidates:
                # The chosen release is immutable and belongs to the same
                # prepared launcher cut. Re-read *current* dynamic admission
                # and grants rather than retaining a prior allow decision.
                selected = candidate.selected
                if (selected is not None and selected.source == 'local_trial'
                        and trial_launcher_blocker(observe_runtime_admission(
                            observation.state_dir, selected, store=store))):
                    raise CallerAccessDenied('desktop_application_unavailable')
                if not application_launcher_access_allowed(
                    store, candidate.release, principal, policy, webspace_id,
                    require_addressed=observation.prepared_cut is not None,
                ):
                    raise CallerAccessDenied('desktop_application_unavailable')
    except NavigationProjectionUnavailable as exc:
        raise DesktopPinChoicesUnavailable(exc.reason_code) from exc
    except (FileNotFoundError, ApplicationStoreError) as exc:
        raise DesktopPinChoicesUnavailable('desktop_pin_native_fact_unavailable') from exc
    _current_launcher_cut(observation, webspace_id)
    return row


def desktop_application_choices(webspace_id: str, principal) -> list[dict]:
    return list(_current_pin_observation(webspace_id, principal).choices)


def _present_launcher_layout(launchers: Iterable[tuple[dict, Iterable[str]]], workspace: WebspaceManifest) -> list[dict]:
    from adaos.services.applications.presentation import is_desktop_icon_media

    layout = workspace.desktop_overlay
    pins = set(layout.get('pinnedApplications', ()))
    removed = set(layout.get('installed', {}).get('removedApps', ()))
    order = {reference: position for position, reference in enumerate(layout.get('iconOrder', ()))}
    icons = layout.get('iconMediaOverrides', {})
    rows = []
    for launcher, aliases in launchers:
        reference = launcher['id']
        refs = (reference, *sorted(set(aliases) - {reference}))
        row = {**launcher, 'pinned': bool(pins.intersection(refs)) if 'pinnedApplications' in layout else reference not in removed}
        rank = min((order[ref] for ref in refs if ref in order), default=None)
        if rank is not None:
            row['icon_order_position'] = rank
        for ref in refs:
            icon = icons.get(ref)
            if is_desktop_icon_media(icon):
                row['iconMedia'] = icon
                break
        rows.append(row)
    return rows


def _prepared_owner_launchers(webspace_id: str, principal, policy) -> list[dict] | None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.lifecycle import observe_runtime_admission, trial_launcher_blocker
    from adaos.services.applications.presentation import effective_release_entrypoints, primary_scenario_entrypoint
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.policy.caller import CallerAccessDenied

    ctx = get_ctx()
    state = _application_state_dir(ctx)
    store = get_application_service(state).store
    navigation = ApplicationRegistryProjection(state).navigation
    try:
        inventory = navigation.desktop_inventory(space='workspace', webspace_id=webspace_id,
                                                 include_projects=False)
        if inventory is None:
            return None
        installed = {item.application_id: item for item in inventory.installations
                     if item.status in {'active', 'updating', 'degraded'}}
        placements = {item.application_id: item for item in inventory.selections}
        trials = {item.application_id: item for item in inventory.selected_editions if item.source == 'local_trial'}
        visible = []
        for application_id in sorted(set(installed) | set(trials)):
            app = inventory.definitions.get(application_id) or store.get_application(application_id)
            if app.lifecycle != 'active' or app.kind != 'application':
                continue
            selected = placements.get(application_id) or trials.get(application_id)
            is_trial = selected is not None and selected.source == 'local_trial'
            if is_trial and trial_launcher_blocker(observe_runtime_admission(
                    state, selected, store=store, transition_pending=application_id in inventory.pending_application_ids)):
                continue
            digest = selected.release_digest if selected is not None else installed[application_id].installed_release_digest
            release = inventory.releases.get((application_id, digest))
            display_title = app.display.get('title') or app.slug
            if release is None:
                release = store.get_verified_release_projection(application_id, digest, include_components=True)
            entries = effective_release_entrypoints(app.entrypoints, status=release['entrypoint_status'],
                                                    release_entrypoints=release['entrypoints'])
            primary = primary_scenario_entrypoint(entries)
            if primary is None:
                continue
            reference = primary['presentation_ref']
            scenario_id = reference.removeprefix('scenario:')
            if ('scenario', scenario_id) not in release['component_keys']:
                continue
            catalog = release['catalog']
            visible.append(({'id': reference, 'scenario_id': scenario_id, 'application_id': application_id,
                             'application_release_digest': digest, 'title': str(catalog.get('title') or display_title),
                             'icon': catalog.get('icon') or app.display.get('icon') or 'apps-outline',
                             'version': release['version'], 'release_stage': 'beta' if is_trial else 'stable',
                             'installed': True}, {entry['presentation_ref'] for entry in entries}))
        current = policy.require_attachment_manifest(principal, webspace_id)
        if current.is_dev or current.effective_source_mode != 'workspace':
            raise DesktopPinChoicesUnavailable('desktop_launcher_scope_changed')
        if policy.access.owner not in policy.require_navigation(principal, webspace_id, administer=False).subjects:
            raise CallerAccessDenied('desktop_access_denied')
        if navigation.desktop_catalog_cut(space='workspace', webspace_id=webspace_id) != inventory.cut:
            raise DesktopPinChoicesUnavailable('desktop_pin_basis_changed')
        rows = _present_launcher_layout(visible, current)
        return sorted(rows, key=lambda row: (row['title'].casefold(), row['application_id']))
    except NavigationProjectionUnavailable as exc:
        raise DesktopPinChoicesUnavailable(exc.reason_code) from exc
    except (FileNotFoundError, ApplicationStoreError) as exc:
        raise DesktopPinChoicesUnavailable('desktop_pin_native_fact_unavailable') from exc


def desktop_application_launchers(webspace_id: str, principal, *, application_id: str | None = None) -> list[dict]:
    """Project current launcher metadata for a verified Workspace participant."""
    try:
        return _observe_application_launchers(webspace_id, principal, application_id=application_id)
    except DesktopPinChoicesUnavailable as exc:
        if exc.reason_code not in {
            'desktop_pin_basis_changed', 'desktop_pin_installation_changed', 'desktop_launcher_grant_scope_changed',
        }:
            raise
    # A committed change crossed the read. Observe the complete current cut,
    # including attachment and grants, once more before withholding the result.
    return _observe_application_launchers(webspace_id, principal, application_id=application_id)


def _observe_application_launchers(webspace_id: str, principal, *, application_id: str | None) -> list[dict]:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.desktop_access import DesktopAccessService

    policy = DesktopAccessService()
    initial = policy.require_attachment_manifest(principal, webspace_id)
    if initial.is_dev or initial.effective_source_mode != 'workspace':
        return []
    if application_id is None and policy.access.owner in policy._subjects(principal):
        owner_launchers = _prepared_owner_launchers(webspace_id, principal, policy)
        if owner_launchers is not None:
            return owner_launchers
    observation = _current_pin_observation(webspace_id, principal, application_id=application_id)
    store = get_application_service(observation.state_dir).store
    by_id = {candidate.release.application_id: candidate for candidate in observation.candidates}
    current = policy.require_attachment_manifest(principal, webspace_id)
    if current.is_dev or current.effective_source_mode != 'workspace':
        raise DesktopPinChoicesUnavailable('desktop_launcher_scope_changed')
    rows = []
    try:
        with policy.access.read_batch():
            policy.require_navigation(principal, webspace_id, administer=False)
            for item in observation.choices:
                reference = item['application_ref']
                if not reference.startswith('scenario:'):
                    continue
                candidate = by_id[item['application_id']]
                release = candidate.release
                if not application_launcher_access_allowed(
                    store, release, principal, policy, webspace_id,
                    require_addressed=observation.prepared_cut is not None,
                ):
                    continue
                rows.append(({
                    'id': reference,
                    'scenario_id': reference.removeprefix('scenario:'),
                    'application_id': release.application_id,
                    'application_release_digest': release.release_digest,
                    'title': item['title'],
                    'icon': item['icon'],
                    'version': release.project_release.version,
                    'release_stage': ('beta' if candidate.selected is not None
                                      and candidate.selected.source == 'local_trial' else 'stable'),
                    'installed': True,
                }, item['aliases']))
    except (NavigationProjectionUnavailable, FileNotFoundError, ApplicationStoreError) as exc:
        raise DesktopPinChoicesUnavailable('desktop_launcher_access_unavailable') from exc
    _current_launcher_cut(observation, webspace_id)
    return _present_launcher_layout(rows, current)


def _current_pin_observation(webspace_id: str, principal, *,
                             application_id: str | None = None) -> _DesktopPinObservation:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStoreError

    try:
        return _observe_desktop_application_choices(webspace_id, principal, application_id=application_id)
    except NavigationProjectionUnavailable as exc:
        # Preserve the definitive pre-effect distinction at HTTP/SDK ingress.
        # The endpoint exposes a bounded public reason, not owner diagnostics.
        raise DesktopPinChoicesUnavailable(exc.reason_code) from exc
    except (FileNotFoundError, ApplicationStoreError) as exc:
        raise DesktopPinChoicesUnavailable('desktop_pin_native_fact_unavailable') from exc


def _workspace_pin_refs(row: WebspaceManifest) -> set[str]:
    return set(row.pinned_applications_overlay if row.has_pinned_applications_overlay
               else (row.installed_overlay or {}).get('apps', []))


def _observe_desktop_application_choices(webspace_id: str, principal, *,
                                         application_id: str | None = None) -> _DesktopPinObservation:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.lifecycle import observe_runtime_admission, trial_launcher_blocker
    from adaos.services.applications.presentation import effective_release_entrypoints, home_pin_entrypoint
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.release_interface import declared_release_entrypoints
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.workspaces.index import observe_workspace_manifest

    policy = DesktopAccessService()
    policy.require(principal, webspace_id)
    ctx = get_ctx()
    state = _application_state_dir(ctx)
    store = get_application_service(state).store
    row = observe_workspace_manifest(webspace_id)
    if row is None:
        raise ValueError('desktop_not_found')
    pins = _workspace_pin_refs(row)
    navigation = ApplicationRegistryProjection(state).navigation
    basis = navigation.desktop_launcher_basis(space='workspace', webspace_id=row.workspace_id,
                                               application_id=application_id)
    if basis is None:
        # Startup of an active prepared profile is not permission to scan the
        # entire authority catalog. Only standalone/migration compatibility
        # may use the former native inventory.
        if navigation.interactive_navigation_readiness(
            require_prepared=bool(getattr(ctx, 'application_registry_profile_required', False)),
        ) == 'preparing':
            raise NavigationProjectionUnavailable('desktop_pin_basis_preparing')
        snapshots, _ = store.runtime_channel_catalog_snapshot(include_pending=False)
        placements = {s.application_id: value for s in snapshots
                      if (value := s.placement(row.workspace_id)) is not None}
        editions = tuple(s.selected_edition for s in snapshots if s.selected_edition is not None)
        installations = store.list_installations()
    else:
        placements = {item.application_id: item for item in basis.selections}
        editions = basis.selected_editions
        installations = basis.installations
    installed = {item.application_id: item for item in installations
                 if item.status in {'active', 'updating', 'degraded'}}
    # A first local Beta may not have a Stable installation at all. Its
    # selected immutable edition is already a normal application to pin,
    # even when there are no placements anywhere. Never use another
    # room's attachment as the representative selection.
    trials = {item.application_id: item for item in editions if item.source == 'local_trial'}
    application_ids = set(installed) | set(trials)
    if application_id is not None:
        application_ids.intersection_update((application_id,))
    grant_subjects = None
    launcher_scope = frozenset(application_ids)
    grant_applications = None
    if basis is not None and application_id is None:
        subjects = policy._subjects(principal)
        if policy.access.owner not in subjects:
            grant_subjects = frozenset(subject.ref() for subject in subjects)
            grant_applications = navigation.access_grant_application_ids(grant_subjects, launcher_scope)
            if grant_applications is None:
                raise NavigationProjectionUnavailable('access_grant_index_unprepared')
            application_ids.intersection_update(grant_applications)
    items = []
    candidates = []
    for candidate_id in sorted(application_ids):
        installation = installed.get(candidate_id)
        if basis is not None and installation is not None:
            # The prepared candidate read is not a permission or an
            # installation lease. Retain the exact current native installed
            # record at its addressed identity, without a catalog scan.
            try:
                current_installation = store.get_installation(candidate_id)
            except FileNotFoundError as exc:
                raise NavigationProjectionUnavailable('desktop_pin_installation_changed') from exc
            if (current_installation.revision, current_installation.status, current_installation.installed_release_digest) != (
                    installation.revision, installation.status, installation.installed_release_digest):
                raise NavigationProjectionUnavailable('desktop_pin_installation_changed')
            installation = current_installation
        app = store.get_application(candidate_id)
        if app.lifecycle != 'active' or app.kind != 'application':
            continue
        selected = placements.get(candidate_id) or trials.get(candidate_id)
        if selected is not None and selected.source == 'local_trial':
            admission = observe_runtime_admission(state, selected, store=store)
            if trial_launcher_blocker(admission):
                continue
        if selected is None and installation is None:
            continue
        digest = selected.release_digest if selected is not None else installation.installed_release_digest
        release = store.get_release(app.application_id, digest)
        if not application_launcher_access_allowed(
            store, release, principal, policy, webspace_id,
            require_addressed=basis is not None,
        ):
            continue
        status, declared, _ = declared_release_entrypoints(release.project_release)
        entrypoints = effective_release_entrypoints(app.entrypoints, status=status, release_entrypoints=declared)
        primary = home_pin_entrypoint(entrypoints)
        if primary is None:
            continue
        reference = primary['presentation_ref']
        # The release just read above is byte-verified and detached. Its
        # member set belongs to the same release used for the access decision;
        # there is no need to reopen the same immutable record for this
        # presentation projection within the current owner cut.
        if reference.startswith('scenario:') and not any(
                item.key == reference for item in release.project_release.components):
            continue
        # Only presentations of the actually admitted edition are editable
        # aliases. A later DEV declaration must not redefine pin authority.
        aliases = {entry['presentation_ref'] for entry in entrypoints}
        items.append({'application_id': app.application_id,
                      'application_release_digest': release.release_digest,
                      'title': str((release.project_release.catalog or {}).get('title') or app.display.get('title') or app.slug),
                      'icon': (release.project_release.catalog or {}).get('icon') or app.display.get('icon') or 'apps-outline',
                      'application_ref': reference, 'aliases': sorted(aliases), 'pinned': bool(pins & aliases)})
        candidates.append(_PinCandidateObservation(release, selected))
    if basis is not None:
        # The same owner cut covers installation/definition, selected edition,
        # the actual placement set and pending projection effects. The grant
        # decisions above still read the exact current application facts;
        # neither this cut nor pin membership grants invocation.
        current = policy.require_attachment_manifest(principal, webspace_id)
        if grant_subjects is not None and (
            frozenset(subject.ref() for subject in policy._subjects(principal)) != grant_subjects
            or navigation.access_grant_application_ids(grant_subjects, launcher_scope) != grant_applications
        ):
            raise NavigationProjectionUnavailable('desktop_launcher_grant_scope_changed')
        if navigation.desktop_catalog_cut(space='workspace', application_id=application_id, webspace_id=webspace_id) != basis.cut:
            raise NavigationProjectionUnavailable('desktop_pin_basis_changed')
        pins = _workspace_pin_refs(current)
        for item in items:
            item['pinned'] = bool(pins.intersection(item['aliases']))
    return _DesktopPinObservation(
        tuple(sorted(items, key=lambda item: (item['title'].casefold(), item['application_id']))),
        tuple(candidates), state, basis.cut if basis is not None else None, application_id,
    )


def observe_delegated_home_pin_targets(
    application_id: str, principal: DesktopPrincipal,
) -> list[tuple[WebspaceManifest, bool]] | None:
    """Return current editable targets, or None for the subnet owner's catalog."""
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces.index import observe_catalog_manifests

    policy = DesktopAccessService()
    catalog = policy.observe_catalog_policy(principal)
    if catalog.owner:
        return None
    capability = 'desktop.applications.pin'
    addresses = catalog.addresses()
    if addresses is not None:
        addresses = tuple(room for room in addresses if catalog.permits(room, capability=capability))
    observed = {}
    for row in observe_catalog_manifests(addresses):
        room = row.workspace_id
        if row.is_dev or not catalog.permits(room, capability=capability):
            continue
        try:
            # The catalog policy is a storage bound. The per-room observation
            # uses the same addressed release and access law as the command.
            policy.require(principal, room, capability=capability)
            observation = _current_pin_observation(room, principal, application_id=application_id)
        except CallerAccessDenied:
            continue
        if observation.choices:
            observed[room] = observation

    targets = []
    for room, observation in observed.items():
        try:
            row = _require_current_pin_effect(observation, principal, policy, room)
        except CallerAccessDenied:
            continue
        if not row.is_dev:
            aliases = observation.choices[0]['aliases']
            targets.append((row, bool(_workspace_pin_refs(row).intersection(aliases))))
    return targets


def set_desktop_application_pins(webspace_id: str, application_ids: list[str], principal) -> list[dict]:
    return _set_desktop_application_pins({webspace_id: set(application_ids)}, principal)[webspace_id]


def set_desktop_application_pin(webspace_id: str, application_id: str, *, pinned: bool, principal,
                                update_icon_order: bool = False) -> dict:
    layout_targets = frozenset({webspace_id}) if update_icon_order else frozenset()
    return set_desktop_application_pin_states(
        application_id, {webspace_id: pinned}, principal, layout_targets=layout_targets,
    )[webspace_id]


def set_desktop_application_pin_states(application_id: str, states: Mapping[str, bool], principal, *,
                                      layout_targets: frozenset[str]) -> dict[str, dict]:
    """Set one Application's pin state across all addressed Home desktops."""
    requested = {room: {application_id} if pinned else set() for room, pinned in states.items()}
    choices = _set_desktop_application_pins(requested, principal, application_id=application_id,
                                            layout_targets=layout_targets)
    return {room: items[0] for room, items in choices.items()}


def _set_desktop_application_pins(requested_by_room: Mapping[str, set[str]], principal, *,
                                  application_id: str | None = None,
                                  layout_targets: frozenset[str] = frozenset()) -> dict[str, list[dict]]:
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.io_web.desktop import DesktopApplicationPinEdit, WebDesktopService
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces.index import WorkspaceOverlayConflict

    policy = DesktopAccessService()
    service = WebDesktopService()
    observed = {}
    for room, requested in requested_by_room.items():
        policy.require(principal, room, capability='desktop.applications.pin')
        observation = _current_pin_observation(room, principal, application_id=application_id)
        choices = observation.choices
        if (application_id is not None and not choices) or requested - {item['application_id'] for item in choices}:
            raise CallerAccessDenied('desktop_application_unavailable')
        workspace = policy.require_attachment_manifest(principal, room)
        snapshot = service.get_snapshot(room)
        if not workspace.has_pinned_applications_overlay:
            snapshot.pinned_applications = list(dict.fromkeys([
                *snapshot.pinned_applications,
                *_observe_default_local_pins(room, observation, workspace),
            ]))
        observed[room] = (observation, snapshot)

    if len({observation.prepared_cut for observation, _ in observed.values()}) > 1:
        raise DesktopPinChoicesUnavailable('desktop_pin_basis_changed')

    # Finish the live permission and release checks after all snapshot reads.
    # The Workspace writer merges the result into the current overlay rows.
    edits = []
    for room, (observation, snapshot) in observed.items():
        update_icon_order = room in layout_targets
        row = _require_current_pin_effect(observation, principal, policy, room, update_icon_order=update_icon_order)
        requested = requested_by_room[room]
        edits.append(DesktopApplicationPinEdit(
            workspace=row, snapshot=snapshot,
            application_aliases={item['application_id']: tuple(item['aliases']) for item in observation.choices},
            selected=[item['application_ref'] for item in observation.choices if item['application_id'] in requested],
            update_icon_order=update_icon_order,
        ))
    try:
        reconciled = service._commit_application_pins(edits)
    except WorkspaceOverlayConflict as exc:
        raise DesktopPinChoicesUnavailable('desktop_pin_workspace_changed') from exc
    return {
        room: [{**item, 'pinned': item['application_id'] in requested_by_room[room],
                **({'projection_reconciled': reconciled[room]} if room in layout_targets else {})}
               for item in observation.choices]
        for room, (observation, _) in observed.items()
    }


def _observe_default_local_pins(webspace_id: str, observation: _DesktopPinObservation,
                                workspace: WebspaceManifest) -> list[str]:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.scenario.webspace_runtime import WebspaceScenarioRuntime

    try:
        # A first explicit edit starts from current owner defaults. The shared
        # Layout intentionally contains only the shared half of those defaults.
        scenarios = WebspaceScenarioRuntime()._list_desktop_scenarios(
            'workspace', webspace_id=webspace_id, require_addressed=observation.prepared_cut is not None,
        )
    except NavigationProjectionUnavailable as exc:
        raise DesktopPinChoicesUnavailable(exc.reason_code) from exc
    removed = set(workspace.installed_overlay.get('removedApps', ()))
    defaults = [f'scenario:{entry[0]}' for entry in scenarios if len(entry) > 5 and entry[4] and entry[5]]
    return [reference for reference in defaults if reference not in removed]


def authorize_application_pin_refs(webspace_id: str, items: list[str]) -> None:
    """Keep legacy HTTP/SDK pin writes within the same delegated choices."""
    from adaos.services.desktop_access import DesktopAccessService, require_sdk_desktop
    from adaos.services.policy.caller import CallerAccessDenied, current_caller
    if current_caller() is None:
        return
    principal = require_sdk_desktop(webspace_id, capability='desktop.applications.pin')
    policy = DesktopAccessService()
    if policy.allowed(principal, webspace_id, administer=True):
        return
    observation = _current_pin_observation(webspace_id, principal)
    editable = {alias for choice in observation.choices for alias in choice['aliases']}
    row = _require_current_pin_effect(observation, principal, policy, webspace_id)
    current = _workspace_pin_refs(row)
    requested = set(items)
    if (requested ^ current) - editable:
        raise CallerAccessDenied('desktop_application_unavailable')
