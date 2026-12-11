"""Node-independent Home Application choices from subnet installation facts."""
from pathlib import Path
from datetime import datetime, timezone

from adaos.services.agent_context import get_ctx
from adaos.services.applications import get_application_service


def home_applications() -> list[dict]:
    from adaos.services.applications.presentation import effective_release_entrypoints, primary_scenario_entrypoint
    from adaos.services.applications.store import ApplicationStoreError

    ctx = get_ctx()
    state = Path(getattr(ctx, 'authority_state_dir', None) or ctx.paths.state_dir())
    store = get_application_service(state).store
    installed = [item for item in store.list_installations()
                 if item.status in {'active', 'updating', 'degraded'}]
    items = [{'application_id': 'core:desktop', 'title': 'Desktop', 'scenario_id': 'web_desktop'}]
    for installation in sorted(installed, key=lambda item: item.application_id):
        try:
            app = store.get_application(installation.application_id)
            release = store.get_verified_release_projection(
                app.application_id, installation.installed_release_digest, include_components=True,
            )
        except (FileNotFoundError, ApplicationStoreError, ValueError):
            # An unavailable installed edition cannot supply a Home launcher.
            continue
        entry = primary_scenario_entrypoint(effective_release_entrypoints(
            app.entrypoints, status=release.get('entrypoint_status', 'legacy'),
            release_entrypoints=release.get('entrypoints', ()),
        ))
        if entry is None:
            continue  # Modal-only Applications cannot be a desktop's Home.
        scenario_id = entry['presentation_ref'].split(':', 1)[1]
        if ('scenario', scenario_id) not in release['component_keys']:
            continue
        items.append({'application_id': app.application_id,
                      'title': str((release.get('catalog') or {}).get('title') or app.display.get('title') or app.slug),
                      'scenario_id': scenario_id})
    return items


def resolve_home_application(application_id: str) -> dict:
    for entry in home_applications():
        if entry['application_id'] == application_id:
            return entry
    raise ValueError('home_application_unavailable')


def _application_available(store, release, principal, policy, webspace_id: str) -> bool:
    """Observe existing Application grants; pinning never creates access."""
    from adaos.domain.application_access import evaluate_application_access

    subjects = policy._subjects(principal)
    if policy.access.owner in subjects:
        return True
    profile = release.permission_profile
    roles = release.application_roles
    session = policy.access.store.get_session(principal.session_id or '') or {}
    chain = {'webspace_id': webspace_id, 'session_ref': 'session:' + principal.session_id if principal.session_id else '',
             'device_ref': 'device:' + str(session['device_id']) if session.get('device_id') else ''}
    for subject in subjects:
        for grant in store.list_application_access_grants(release.application_id, subject_ref=subject.ref()):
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


def desktop_application_choices(webspace_id: str, principal) -> list[dict]:
    from adaos.services.applications.lifecycle import observe_runtime_admission, trial_launcher_blocker
    from adaos.services.applications.presentation import effective_release_entrypoints, primary_scenario_entrypoint
    from adaos.services.applications.release_interface import declared_release_entrypoints
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.workspaces.index import get_workspace

    policy = DesktopAccessService()
    policy.require(principal, webspace_id)
    ctx = get_ctx()
    state = Path(getattr(ctx, 'authority_state_dir', None) or ctx.paths.state_dir())
    store = get_application_service(state).store
    row = get_workspace(webspace_id)
    if row is None:
        raise ValueError('desktop_not_found')
    pins = set(row.pinned_applications_overlay if row.has_pinned_applications_overlay
               else (row.installed_overlay or {}).get('apps', []))
    snapshots, _ = store.runtime_channel_catalog_snapshot(include_pending=False)
    channels = {snapshot.application_id: snapshot for snapshot in snapshots}
    installed = {item.application_id: item for item in store.list_installations()
                 if item.status in {'active', 'updating', 'degraded'}}
    # A first local Beta may not have a Stable installation at all. Its
    # selected immutable edition is already a normal application to pin,
    # even when there are no placements anywhere. Never use another
    # room's attachment as the representative selection.
    application_ids = set(installed) | {
        snapshot.application_id for snapshot in snapshots
        if snapshot.selected_edition is not None and snapshot.selected_edition.source == 'local_trial'
    }
    items = []
    for application_id in sorted(application_ids):
        installation = installed.get(application_id)
        app = store.get_application(application_id)
        if app.lifecycle != 'active' or app.kind != 'application':
            continue
        channel = channels.get(application_id)
        selected = channel.placement(webspace_id) if channel is not None else None
        if (selected is None and channel is not None and channel.selected_edition is not None
                and channel.selected_edition.source == 'local_trial'):
            selected = channel.selected_edition
        if selected is not None and selected.source == 'local_trial':
            admission = observe_runtime_admission(state, selected, store=store)
            if trial_launcher_blocker(admission):
                continue
        if selected is None and installation is None:
            continue
        digest = selected.release_digest if selected is not None else installation.installed_release_digest
        release = store.get_release(app.application_id, digest)
        if not _application_available(store, release, principal, policy, webspace_id):
            continue
        status, declared, _ = declared_release_entrypoints(release.project_release)
        entrypoints = effective_release_entrypoints(app.entrypoints, status=status, release_entrypoints=declared)
        primary = primary_scenario_entrypoint(entrypoints)
        if primary is None:
            primary = next((entry for entry in entrypoints
                            if ':' not in str(entry.get('presentation_ref') or '')), None)
        if primary is None:
            continue
        reference = primary['presentation_ref']
        if reference.startswith('scenario:') and not store.release_has_component(
                app.application_id, digest, kind='scenario', artifact_id=reference.split(':', 1)[1]):
            continue
        # Only presentations of the actually admitted edition are editable
        # aliases. A later DEV declaration must not redefine pin authority.
        aliases = {entry['presentation_ref'] for entry in entrypoints}
        items.append({'application_id': app.application_id,
                      'title': str((release.project_release.catalog or {}).get('title') or app.display.get('title') or app.slug),
                      'icon': (release.project_release.catalog or {}).get('icon') or app.display.get('icon') or 'apps-outline',
                      'application_ref': reference, 'aliases': sorted(aliases), 'pinned': bool(pins & aliases)})
    return sorted(items, key=lambda item: (item['title'].casefold(), item['application_id']))


def set_desktop_application_pins(webspace_id: str, application_ids: list[str], principal) -> list[dict]:
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.io_web.desktop import WebDesktopService, WebDesktopInstalled
    from adaos.services.policy.caller import CallerAccessDenied, verified_caller

    DesktopAccessService().require(principal, webspace_id, capability='desktop.applications.pin')
    choices = desktop_application_choices(webspace_id, principal)
    requested = set(application_ids)
    if requested - {item['application_id'] for item in choices}:
        raise CallerAccessDenied('desktop_application_unavailable')
    service = WebDesktopService()
    snapshot = service.get_snapshot(webspace_id)
    editable = {alias for item in choices for alias in item['aliases']}
    pins = [item for item in snapshot.pinned_applications if item not in editable]
    selected = [item['application_ref'] for item in choices if item['application_id'] in requested]
    installed = list(dict.fromkeys([*snapshot.installed.apps, *selected]))
    # All identities and access were checked above. This is a presentation
    # reconciliation of already installed Applications, not an installation.
    with verified_caller(None):
        service.set_installed_with_live_room(WebDesktopInstalled(
            apps=installed, widgets=snapshot.installed.widgets,
            removed_apps=[item for item in snapshot.installed.removed_apps if item not in selected],
            removed_widgets=snapshot.installed.removed_widgets), webspace_id)
        service.set_pinned_applications_with_live_room([*pins, *selected], webspace_id)
    return [{**item, 'pinned': item['application_id'] in requested} for item in choices]


def authorize_application_pin_refs(webspace_id: str, items: list[str]) -> None:
    """Keep legacy HTTP/SDK pin writes within the same delegated choices."""
    from adaos.services.desktop_access import DesktopAccessService, require_sdk_desktop
    from adaos.services.policy.caller import CallerAccessDenied, current_caller
    from adaos.services.workspaces.index import get_workspace

    if current_caller() is None:
        return
    principal = require_sdk_desktop(webspace_id, capability='desktop.applications.pin')
    if DesktopAccessService().allowed(principal, webspace_id, administer=True):
        return
    choices = desktop_application_choices(webspace_id, principal)
    editable = {alias for choice in choices for alias in choice['aliases']}
    row = get_workspace(webspace_id)
    current = set(row.pinned_applications_overlay if row.has_pinned_applications_overlay
                  else (row.installed_overlay or {}).get('apps', []))
    requested = set(items)
    if (requested ^ current) - editable:
        raise CallerAccessDenied('desktop_application_unavailable')
