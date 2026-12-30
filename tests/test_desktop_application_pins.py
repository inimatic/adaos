from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sqlite3

import pytest

from adaos.domain.application_access import ApplicationAccessGrant, ApplicationPermissionProfile, ApplicationRoleDeclaration
from adaos.domain.personalization_access import SubjectRef
from adaos.services import desktop_applications, personalization_runtime
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.io_web import desktop
from adaos.services.io_web.desktop import WebDesktopService
from adaos.services.workspaces import index


@pytest.fixture
def pins(tmp_path, monkeypatch):
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / 'access.json'), owner=SubjectRef('user', 'owner'))
    monkeypatch.setattr(personalization_runtime, 'personalization_access_service', lambda *_: access)
    policy = DesktopAccessService(access)
    owner = DesktopPrincipal(access.owner)
    user = DesktopPrincipal(SubjectRef('user', 'visitor'))
    grant = policy.share(owner, 'desk', user.actor)
    policy.set_permissions(owner, 'desk', grant['grant_id'], ['desktop.applications.pin'])
    index.ensure_workspace('desk')
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:private'])
    profile = ApplicationPermissionProfile.from_legacy_permissions(['workspace.read'])
    role = ApplicationRoleDeclaration(role_id='viewer', title='Viewer', grants=('read',), requires_permissions=('workspace.read',))
    def app(name):
        return SimpleNamespace(application_id=name, slug=name, lifecycle='active', kind='application',
            display={'title': name}, entrypoints=({'entrypoint_id': 'main', 'presentation_ref': 'scenario:' + name},))
    releases = {name: SimpleNamespace(application_id=name, permission_profile=profile, application_roles=(role,),
        release_digest='sha256:' + ('a' if name == 'allowed' else 'b') * 64,
        project_release=SimpleNamespace(catalog={}, version='1.0.0', components=(SimpleNamespace(key='scenario:' + name),)))
        for name in ['allowed', 'private', 'removed']}
    grants = [ApplicationAccessGrant(grant_id='appgrant', subject_ref='user:visitor', application_id='allowed',
        application_roles=('viewer',), permission_ceiling=('workspace.read',), explicit_denies=(), constraints={},
        issuer_ref='user:owner', reviewed_permission_profile_digest=profile.digest)]
    store = SimpleNamespace(list_runtime_selections=lambda: [],
        list_installations=lambda: [SimpleNamespace(application_id=name, installed_release_digest=name,
            status='removed' if name == 'removed' else 'active') for name in releases],
        get_application=app, get_release=lambda _, digest: releases[digest], release_has_component=lambda *_, **__: True,
        list_application_access_grants=lambda application_id, subject_ref: [item for item in grants
            if item.application_id == application_id and item.subject_ref == subject_ref])
    def channel_catalog(**_kwargs):
        grouped = {}
        for selection in store.list_runtime_selections():
            grouped.setdefault(selection.application_id, []).append(selection)
        return tuple(SimpleNamespace(
            application_id=identity, selected_edition=values[0],
            placement=lambda room, values=values: next((item for item in values if item.webspace_id == room), None),
        ) for identity, values in grouped.items()), ()
    store.runtime_channel_catalog_snapshot = channel_catalog
    monkeypatch.setattr(desktop_applications, 'get_application_service', lambda _: SimpleNamespace(store=store))
    writes = []
    snapshot = SimpleNamespace(pinned_applications=['scenario:private'],
        installed=desktop.WebDesktopInstalled(apps=['scenario:private'], widgets=[]))
    service = WebDesktopService()

    def observe_projection(host):
        row = index.get_workspace(host)
        installed = row.installed_overlay
        value = desktop.WebDesktopInstalled(apps=installed['apps'], widgets=installed['widgets'])
        writes.append(('installed', value, host))
        writes.append(('pinned', row.pinned_applications_overlay, host))

    monkeypatch.setattr(service, 'get_snapshot', lambda _: snapshot)
    monkeypatch.setattr(service, '_project_current_application_pins', observe_projection)
    monkeypatch.setattr(desktop, 'WebDesktopService', lambda: service)
    return SimpleNamespace(owner=owner, user=user, policy=policy, grant=grant, grants=grants, writes=writes, store=store)


def test_choices_are_installed_and_authorized_for_the_current_subject(pins):
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.user)] == ['allowed']
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.owner)] == ['allowed', 'private']


def test_launcher_catalog_hides_exact_release_and_pin_from_other_participants(pins):
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:allowed', 'scenario:private'])
    visitor = desktop_applications.desktop_application_launchers('desk', pins.user)
    owner = desktop_applications.desktop_application_launchers('desk', pins.owner)
    assert visitor == [{
        'id': 'scenario:allowed', 'scenario_id': 'allowed', 'application_id': 'allowed',
        'application_release_digest': 'sha256:' + 'a' * 64, 'title': 'allowed',
        'icon': 'apps-outline', 'version': '1.0.0', 'release_stage': 'stable',
        'installed': True, 'pinned': True,
    }]
    assert [row['application_id'] for row in owner] == ['allowed', 'private']
    pins.grants[0] = replace(pins.grants[0], status='revoked')
    assert desktop_applications.desktop_application_launchers('desk', pins.user) == []


def test_launcher_layout_reads_current_grants_and_retains_hidden_order_on_edit(pins, monkeypatch):
    from adaos.services import application_launcher_events as events

    emitted = []
    monkeypatch.setattr(events, 'publish_workspace_application_layout_changed', emitted.append)
    public = 'scenario:fixture-shared'
    hidden, visible = 'scenario:private', 'scenario:allowed'
    icon = {'path': '/media/files/content/fixture.png', 'mime': 'image/png', 'sha256': 'd' * 64}
    index.set_workspace_icon_order_overlay('desk', [hidden, public, visible])
    index.set_workspace_icon_media_item('desk', visible, icon)
    index.set_workspace_icon_media_item('desk', hidden, icon)
    index.set_workspace_icon_order_overlay('desk', [visible, public], visible=frozenset({visible, public}))

    manifest = index.observe_workspace_manifest('desk')
    assert manifest.icon_order_overlay == [hidden, visible, public]
    assert manifest.pinned_applications_overlay == [hidden]
    assert emitted == ['desk'] * 4
    rows = desktop_applications.desktop_application_launchers('desk', pins.user)
    assert [row['id'] for row in rows] == [visible]
    assert rows[0]['iconMedia'] == icon
    assert rows[0]['icon_order_position'] == 1


def test_layout_wake_requires_attachment_and_exports_only_the_room(pins):
    from adaos.services.application_launcher_events import (
        WORKSPACE_APPLICATION_LAYOUT_CHANGED_TOPIC, WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC,
    )
    from adaos.services.desktop_access import desktop_event_message

    message = {'kind': WORKSPACE_APPLICATION_LAYOUT_CHANGED_TOPIC,
               'payload': {'webspace_id': 'desk', 'internal': 'fixture-only'}}
    assert desktop_event_message(pins.user, message) == {**message, 'payload': {'webspace_id': 'desk'}}
    assert desktop_event_message(pins.user, {**message, 'kind': WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC}) is None
    index.ensure_workspace('other-layout')
    assert desktop_event_message(pins.user, {**message, 'payload': {'webspace_id': 'other-layout'}}) is None


def test_first_explicit_pin_preserves_current_native_defaults(pins, monkeypatch):
    from adaos.services.scenario.webspace_runtime import WebspaceScenarioRuntime

    index.set_workspace_desktop_overlay('desk', {})
    service = WebDesktopService()
    monkeypatch.setattr(service, 'get_snapshot', lambda _: SimpleNamespace(
        pinned_applications=[], installed=desktop.WebDesktopInstalled(apps=[], widgets=[]),
    ))
    monkeypatch.setattr(WebspaceScenarioRuntime, '_list_desktop_scenarios', lambda *_args, **_kwargs: [
        (name, name, 'apps-outline', '', name, 'sha256:' + 'b' * 64) for name in ('allowed', 'private')
    ])

    choices = desktop_applications.set_desktop_application_pins('desk', [], pins.user)

    assert choices[0]['pinned'] is False
    assert index.observe_workspace_manifest('desk').pinned_applications_overlay == ['scenario:private']


def test_pin_aliases_and_title_follow_the_exact_release_not_the_dev_definition(pins):
    frozen = pins.store.get_release('allowed', 'allowed').project_release
    frozen.catalog['title'] = 'Frozen edition'
    frozen.components = (SimpleNamespace(key='scenario:frozen_allowed'),)
    frozen.composition_lock = SimpleNamespace(
        members=(SimpleNamespace(ref='scenario:frozen_allowed'),),
        entrypoints=({'id': 'main', 'presentation': 'scenario:frozen_allowed'},),
    )
    choices = desktop_applications.desktop_application_choices('desk', pins.user)
    assert choices[0]['application_ref'] == 'scenario:frozen_allowed'
    assert choices[0]['aliases'] == ['scenario:frozen_allowed']
    assert choices[0]['title'] == 'Frozen edition'


@pytest.mark.parametrize('change', ['revoked', 'expired', 'profile', 'scope', 'denied'])
def test_access_is_rechecked_for_each_choice_read(pins, change):
    original = pins.grants[0]
    changes = {'revoked': {'status': 'revoked'}, 'expired': {'expires_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()},
               'profile': {'reviewed_permission_profile_digest': 'sha256:' + 'a' * 64},
               'scope': {'constraints': {'webspace_id': 'another'}}, 'denied': {'permission_ceiling': (), 'explicit_denies': ('workspace.read',)}}
    pins.grants[0] = replace(original, **changes[change])
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []


def test_checklist_preserves_inaccessible_pins_and_reconciles_only_installed_apps(pins):
    result = desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    assert result[0]['pinned']
    assert pins.writes[0][1].apps == ['scenario:private', 'scenario:allowed']
    assert pins.writes[1] == ('pinned', ['scenario:private', 'scenario:allowed'], 'desk')


def test_unavailable_application_cannot_be_submitted_by_forging_a_checkbox(pins):
    with pytest.raises(CallerAccessDenied):
        desktop_applications.set_desktop_application_pins('desk', ['private'], pins.user)
    assert pins.writes == []


def test_revoked_desktop_permission_blocks_pin_writes(pins):
    pins.policy.set_permissions(pins.owner, 'desk', pins.grant['grant_id'], [])
    with pytest.raises(CallerAccessDenied):
        desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    assert pins.writes == []


def test_pin_notification_is_scoped_to_the_committed_effect(pins, monkeypatch):
    from adaos.services import application_launcher_events as events

    notices = []
    dashboards = []

    def observe(workspace_id):
        row = index.observe_workspace_manifest(workspace_id)
        notices.append((workspace_id, row.pinned_applications_overlay))

    def observe_dashboard(application_id, workspace_id):
        row = index.observe_workspace_manifest(workspace_id)
        dashboards.append((application_id, workspace_id, row.pinned_applications_overlay))

    monkeypatch.setattr(events, 'publish_workspace_application_pins_changed', observe)
    monkeypatch.setattr(events, 'publish_application_dashboard_pin_changed', observe_dashboard)
    desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    assert notices == [('desk', ['scenario:private', 'scenario:allowed'])]
    assert dashboards == [('allowed', 'desk', ['scenario:private', 'scenario:allowed'])]
    desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    index.set_workspace_icon_order_overlay('desk', ['scenario:allowed'])
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:allowed', 'scenario:private'])
    assert len(notices) == 1

    before = index.observe_workspace_manifest('desk')
    absent = replace(before, workspace_id='absent-desk')
    with pytest.raises(index.WorkspaceOverlayConflict):
        index.patch_existing_workspace_overlays([
            (before, lambda overlay: overlay['desktop'].update(pinnedApplications=[])),
            (absent, lambda overlay: None),
        ])
    assert index.observe_workspace_manifest('desk') == before
    assert len(notices) == 1
    assert len(dashboards) == 1
    desktop_applications.set_desktop_application_pins('desk', [], pins.user)
    assert dashboards[-1] == ('allowed', 'desk', ['scenario:private'])


def test_legacy_pin_refs_cannot_bypass_application_access(pins):
    from adaos.services.policy.caller import verified_caller
    with verified_caller(pins.user.actor):
        with pytest.raises(CallerAccessDenied):
            WebDesktopService._persist_overlay_pinned_applications('desk', ['scenario:private', 'scenario:removed'])
        with pytest.raises(CallerAccessDenied):
            WebDesktopService._persist_overlay_pinned_applications('desk', [])
        WebDesktopService._persist_overlay_pinned_applications('desk', ['scenario:private', 'scenario:allowed'])
    assert index.get_workspace('desk').pinned_applications_overlay == ['scenario:private', 'scenario:allowed']


@pytest.mark.parametrize(('admission', 'host', 'kind', 'available'), [
    ('admitted', 'desk', 'temporary_trial', True), ('expiring', 'desk', 'temporary_trial', True),
    ('expired', 'desk', 'temporary_trial', False), ('admitted', 'another', 'temporary_trial', True),
    ('admitted', 'another', 'installed_local_beta', True),
])
def test_checklist_respects_trial_admission_and_desktop(pins, monkeypatch, admission, host, kind, available):
    from adaos.services.applications import lifecycle
    pins.store.list_runtime_selections = lambda: [SimpleNamespace(application_id='allowed', webspace_id=host,
        source='local_trial', release_digest='allowed')]
    monkeypatch.setattr(lifecycle, 'observe_runtime_admission', lambda *_, **__: {'admission': admission, 'admission_kind': kind})
    choices = desktop_applications.desktop_application_choices('desk', pins.user)
    assert bool(choices) == available


def test_first_temporary_beta_is_pinnable_without_a_stable_installation(pins, monkeypatch):
    from adaos.services.applications import lifecycle
    original = pins.store.list_installations()
    pins.store.list_installations = lambda: [item for item in original if item.application_id != 'allowed']
    pins.store.list_runtime_selections = lambda: [SimpleNamespace(application_id='allowed', webspace_id='other',
        source='local_trial', release_digest='allowed')]
    monkeypatch.setattr(lifecycle, 'observe_runtime_admission', lambda *_, **__: {
        'admission': 'admitted', 'admission_kind': 'temporary_trial'})
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.user)] == ['allowed']
    result = desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    assert result[0]['pinned'] is True
    assert pins.store.list_runtime_selections()[0].webspace_id == 'other'  # no effect on runtime placement
    pins.grants.clear()
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []  # grants still govern access


def test_unplaced_native_beta_is_pinnable_without_fabricating_runtime_placement(pins):
    from adaos.domain.application import RuntimeSelection
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore

    ctx = get_ctx()
    state = Path(getattr(ctx, 'authority_state_dir', None) or ctx.paths.state_dir())
    digest = 'sha256:' + 'a' * 64
    channel = ApplicationRuntimeChannel(state, 'allowed')
    placement = channel.select(RuntimeSelection(
        webspace_id='former', application_id='allowed', source='local_trial',
        release_digest=digest, runtime_root_ref='trial:candidate', revision=1,
    ), expected_revision=0)
    assert channel.detach_placement(placement, expected_channel=channel.read_snapshot().review_payload()) == 'detached'
    unplaced = channel.read_snapshot()
    assert unplaced.selected_edition is not None and unplaced.placements == ()
    native_store = ApplicationStore(state)
    pins.store.runtime_channel_catalog_snapshot = native_store.runtime_channel_catalog_snapshot
    pins.store.list_runtime_selections = native_store.list_runtime_selections
    assert pins.store.list_runtime_selections() == ()
    original = pins.store.list_installations()
    pins.store.list_installations = lambda: [item for item in original if item.application_id != 'allowed']
    get_release = pins.store.get_release
    pins.store.get_release = lambda application_id, release: get_release(
        application_id, 'allowed' if application_id == 'allowed' and release == digest else release)
    activation = TrialActivationStore(state / 'artifact_pipeline/trial-activations')
    fact = activation.save({'schema': TRIAL_ACTIVATION_SCHEMA, 'status': 'active',
        'candidate_ref': {'candidate_id': 'candidate', 'release_digest': digest},
        'expires_at': (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()})

    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.user)] == ['allowed']
    assert desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)[0]['pinned']
    assert channel.read_snapshot() == unplaced
    grant = pins.grants.pop()
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []
    pins.grants.append(grant)
    activation.save({**fact, 'expires_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []
    before = list(pins.writes)
    with pytest.raises(CallerAccessDenied):
        desktop_applications.set_desktop_application_pins('desk', ['allowed'], pins.user)
    assert pins.writes == before and channel.read_snapshot() == unplaced


@pytest.fixture
def prepared_pins(pins, monkeypatch):
    from adaos.domain.application import RuntimeSelection
    from adaos.services.agent_context import get_ctx
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import ApplicationAccessService, ApplicationService, ApplicationStore
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore
    from test_application_access_service import _application, _profile, _roles
    from test_application_registry_navigation import application, installation, release

    ctx = get_ctx()
    state = Path(getattr(ctx, 'authority_state_dir', None) or ctx.paths.state_dir())
    store = ApplicationStore(state)
    service = ApplicationService(store)
    app = service.register(_application())
    profile = _profile()
    base_release = release(app, 'family_tasks', declared=False)
    project = replace(base_release.project_release, permissions=profile.flat_permissions,
                      release_digest=None).seal()
    beta = service.register_release(replace(base_release, project_release=project,
        accepted_candidate_id='candidate-family-tasks', permission_profile=profile,
        application_roles=_roles(profile), provenance_refs=(project.release_digest,), lifecycle='trial'))
    digest = beta.release_digest
    access = ApplicationAccessService(service)
    grant = access.grant_access('family_tasks', release_digest=digest, subject_ref=pins.user.actor.ref(),
        application_roles=('viewer',), permission_ceiling=('workspace.read',),
        issuer_ref=pins.owner.actor.ref(), idempotency_key='pin-visitor')
    assert store.get_release('family_tasks', digest) == beta
    placement = store.save_runtime_selection(RuntimeSelection(
        webspace_id='former', application_id=beta.application_id, source='local_trial', release_digest=digest,
        runtime_root_ref='trial:' + beta.accepted_candidate_id, revision=1,
    ), expected_revision=0)
    assert store.detach_runtime_placement(placement) == 'detached'
    native = store.read_application_runtime_channel(beta.application_id)
    assert native.selected_edition is not None and native.placements == ()
    activation = TrialActivationStore(state / 'artifact_pipeline/trial-activations')
    fact = activation.save({'schema': TRIAL_ACTIVATION_SCHEMA, 'status': 'active',
        'candidate_ref': {'candidate_id': beta.accepted_candidate_id, 'release_digest': digest},
        'expires_at': (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()})

    stable_app = application('stable_pin', 'stable_screen')
    stable = release(stable_app, 'stable_screen')
    store.save_application(stable_app, expected_revision=0)
    store.put_release(stable)
    store.save_installation(installation(stable), expected_revision=0)
    nav = ApplicationRegistryProjection(state).navigation
    nav.rebuild(store)
    assert nav.desktop_launcher_basis(space='workspace', webspace_id='desk') is not None
    monkeypatch.setattr(desktop_applications, 'get_application_service', lambda _: service)
    monkeypatch.setattr(store, 'runtime_channel_catalog_snapshot',
                        lambda **_: pytest.fail('prepared pin choices must not scan native channels'))
    monkeypatch.setattr(store, 'list_installations',
                        lambda: pytest.fail('prepared pin choices must not scan all installations'))
    monkeypatch.setattr(store, 'release_has_component',
                        lambda *_, **__: pytest.fail('pin membership must reuse the just verified release'))
    return SimpleNamespace(pins=pins, store=store, nav=nav, beta=beta, native=native, stable=stable,
                           activation=activation, fact=fact, access=access, grant=grant)


def test_prepared_pin_basis_uses_exact_release_access_and_unplaced_logical_trial(prepared_pins, monkeypatch):
    from adaos.services.applications import registry_catalog

    monkeypatch.setattr(registry_catalog, '_desktop_definitions',
                        lambda *_: pytest.fail('pin basis must not hydrate materialization catalog definitions'))
    monkeypatch.setattr(registry_catalog, '_desktop_releases',
                        lambda *_: pytest.fail('pin basis must not hydrate materialization catalog releases'))
    r = prepared_pins
    choices = desktop_applications.desktop_application_choices('desk', r.pins.user)
    assert [(item['application_id'], item['application_ref']) for item in choices] == [
        ('family_tasks', 'scenario:family_tasks')]
    assert {item['application_id'] for item in desktop_applications.desktop_application_choices('desk', r.pins.owner)} == {
        'family_tasks', 'stable_pin'}
    assert desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)[0]['pinned']
    assert r.store.read_application_runtime_channel('family_tasks') == r.native
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.pins.owner.actor.ref())
    assert desktop_applications.desktop_application_choices('desk', r.pins.user) == []
    r.activation.save({**r.fact, 'expires_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', r.pins.owner)] == [
        'stable_pin']
    assert r.store.read_application_runtime_channel('family_tasks') == r.native


@pytest.mark.parametrize('operation', ['launchers', 'choices', 'pin'])
def test_paired_desktop_addresses_only_grant_bearing_applications(prepared_pins, monkeypatch, operation):
    r = prepared_pins
    get_release = r.store.get_release
    releases = []

    def observe(application_id, release_digest):
        releases.append(application_id)
        return get_release(application_id, release_digest)

    monkeypatch.setattr(r.store, 'get_release', observe)
    r.nav.begin_access_grant(replace(r.grant, grant_id='unrelated-grant',
        application_id=r.stable.application_id, subject_ref='user:other', revision=1))
    r.nav.begin_access_grant(replace(r.grant, grant_id='uninstalled-grant',
        application_id='uninstalled', revision=1))

    def observe_choices():
        if operation == 'launchers':
            return desktop_applications.desktop_application_launchers('desk', r.pins.user)
        if operation == 'choices':
            return desktop_applications.desktop_application_choices('desk', r.pins.user)
        return desktop_applications.set_desktop_application_pins('desk', [r.beta.application_id], r.pins.user)

    rows = observe_choices()
    assert [row['application_id'] for row in rows] == [r.beta.application_id]
    if operation == 'launchers':
        assert rows[0]['application_release_digest'] == r.beta.release_digest
    assert releases == [r.beta.application_id]
    writes = list(r.pins.writes)
    r.nav.begin_access_grant(replace(r.grant, status='revoked', revision=r.grant.revision + 1))
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='addressed_grant_projection_pending'):
        observe_choices()
    assert r.pins.writes == writes


def test_paired_launcher_reads_one_cut_for_session_and_bound_subject(prepared_pins, monkeypatch):
    import time

    from adaos.domain.personalization_access import SessionKey

    r = prepared_pins
    session = SubjectRef('session', 'paired-pin-session')
    policy = r.pins.policy
    policy.access.put_session(SessionKey(session_id=session.id, key_id='fixture-key',
                                        subject=r.pins.user.actor, expires_at=time.time() + 3600))
    principal = DesktopPrincipal(session, session.id)
    observe = type(r.nav).access_grant_references
    cuts = []

    def record(navigation, app, subject_ref=None, *, subject_refs=None):
        cuts.append((subject_ref, subject_refs))
        return observe(navigation, app, subject_ref, subject_refs=subject_refs)

    monkeypatch.setattr(type(r.nav), 'access_grant_references', record)
    assert desktop_applications.application_launcher_access_allowed(
        r.store, r.beta, principal, policy, 'desk', require_addressed=True,
    )
    assert cuts == [(None, (session.ref(), r.pins.user.actor.ref()))] * 2
    r.access.grant_access(r.beta.application_id, release_digest=r.beta.release_digest,
        subject_ref=session.ref(), application_roles=('viewer',), permission_ceiling=('workspace.read',),
        issuer_ref=r.pins.owner.actor.ref(), idempotency_key='paired-session-grant')
    r.nav.begin_access_grant(replace(r.grant, status='revoked', revision=r.grant.revision + 1))
    cuts.clear()
    assert desktop_applications.application_launcher_access_allowed(
        r.store, r.beta, principal, policy, 'desk', require_addressed=True,
    )
    assert cuts == [(None, (session.ref(), r.pins.user.actor.ref())), (session.ref(), None), (session.ref(), None)]


@pytest.mark.parametrize('keeps_changing', [False, True])
def test_prepared_owner_launcher_reobserves_a_changed_release_once(prepared_pins, monkeypatch, keeps_changing):
    from test_application_registry_navigation import release

    r = prepared_pins
    app = r.store.get_application(r.stable.application_id)
    second = r.store.put_release(release(app, 'stable_screen', version='2.0.0'))
    third = r.store.put_release(release(app, 'stable_screen', version='3.0.0'))
    changes = [second, third] if keeps_changing else [second]
    current_cut = type(r.nav).desktop_catalog_cut
    checked = []

    def observe(navigation, **kwargs):
        checked.append(kwargs['webspace_id'])
        if changes:
            next_release = changes.pop(0)
            record = r.store.get_installation(app.application_id)
            r.store.save_installation(replace(record, installed_release_digest=next_release.release_digest,
                revision=record.revision + 1), expected_revision=record.revision)
        return current_cut(navigation, **kwargs)

    monkeypatch.setattr(type(r.nav), 'desktop_catalog_cut', observe)
    if keeps_changing:
        with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_basis_changed'):
            desktop_applications.desktop_application_launchers('desk', r.pins.owner)
    else:
        rows = desktop_applications.desktop_application_launchers('desk', r.pins.owner)
        stable = next(item for item in rows if item['application_id'] == app.application_id)
        assert stable['application_release_digest'] == second.release_digest
    assert checked == ['desk', 'desk']


def test_launcher_retry_rechecks_the_current_grant(prepared_pins, monkeypatch):
    r = prepared_pins
    current_cut = desktop_applications._current_launcher_cut
    checked = []

    def observe(observation, webspace_id):
        checked.append(webspace_id)
        if len(checked) == 1:
            assert observation.choices[0]['application_id'] == r.beta.application_id
            installation = r.store.get_installation(r.stable.application_id)
            r.store.save_installation(replace(installation, status='removed', revision=installation.revision + 1),
                                      expected_revision=installation.revision)
            r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision,
                                   issuer_ref=r.pins.owner.actor.ref())
        current_cut(observation, webspace_id)

    monkeypatch.setattr(desktop_applications, '_current_launcher_cut', observe)
    assert desktop_applications.desktop_application_launchers('desk', r.pins.user) == []
    assert checked == ['desk', 'desk']


def test_prepared_home_launcher_refresh_is_addressed_and_checks_current_access(prepared_pins, monkeypatch):
    r = prepared_pins
    target = r.beta.application_id
    observed_applications = []
    lookup = r.store.get_release

    def observe(application_id, digest):
        observed_applications.append(application_id)
        return lookup(application_id, digest)

    monkeypatch.setattr(r.store, 'get_release', observe)
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:family_tasks', 'scenario:stable_screen'])
    for principal in (r.pins.owner, r.pins.user):
        rows = desktop_applications.desktop_application_launchers('desk', principal, application_id=target)
        assert [(row['application_id'], row['application_release_digest'], row['pinned']) for row in rows] == [
            (target, r.beta.release_digest, True),
        ]
    assert observed_applications == [target, target]
    assert desktop_applications.desktop_application_launchers(
        'desk', r.pins.user, application_id=r.stable.application_id,
    ) == []
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision,
                           issuer_ref=r.pins.owner.actor.ref())
    assert desktop_applications.desktop_application_launchers('desk', r.pins.user, application_id=target) == []


@pytest.mark.parametrize(('authored_title', 'status'), [
    ('Frozen Stable', 'active'), ('stable_pin', 'active'), (None, 'degraded'),
])
def test_prepared_owner_home_reads_compact_launchers_and_keeps_exact_legacy_titles(
        prepared_pins, monkeypatch, authored_title, status):
    r = prepared_pins
    installed = r.store.get_installation(r.stable.application_id)
    catalog = {'title': authored_title} if authored_title is not None else {}
    project = replace(r.stable.project_release, catalog=catalog, release_digest=None).seal()
    stable = replace(r.stable, project_release=project, provenance_refs=(project.release_digest,))
    r.store.put_release(stable)
    r.store.save_installation(replace(installed, installed_release_digest=stable.release_digest, status=status,
                                      revision=installed.revision + 1), expected_revision=installed.revision)
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:stable_screen'])
    expected = desktop_applications.desktop_application_launchers
    with monkeypatch.context() as legacy:
        legacy.setattr(desktop_applications, '_prepared_owner_launchers', lambda *_: None)
        previous = expected('desk', r.pins.owner)
    monkeypatch.setattr(r.store, 'get_installation', lambda *_: pytest.fail('prepared owner catalog reopened an installation'))
    monkeypatch.setattr(r.store, 'get_application', lambda *_: pytest.fail('prepared owner catalog reopened a definition'))
    monkeypatch.setattr(r.store, 'get_release', lambda *_: pytest.fail('prepared owner catalog opened a full release'))
    monkeypatch.setattr(r.store, 'get_verified_release_projection',
                        lambda *_args, **_kwargs: pytest.fail('prepared owner catalog reopened a release title'))
    rows = expected('desk', r.pins.owner)
    assert rows == previous
    assert {row['release_stage']: row['pinned'] for row in rows} == {'beta': False, 'stable': True}


def test_sdk_single_beta_pin_only_observes_its_addressed_release(prepared_pins, monkeypatch):
    from adaos.sdk import applications
    from adaos.services import desktop_access
    from adaos.services.policy.caller import verified_caller

    r = prepared_pins
    monkeypatch.setattr(desktop_access, 'require_sdk_desktop', lambda *_args, **_kwargs: r.pins.user)
    native_release = r.store.get_release
    reads = []

    def read(application_id, digest):
        reads.append((application_id, digest))
        return native_release(application_id, digest)

    monkeypatch.setattr(r.store, 'get_release', read)
    with verified_caller(r.pins.user.actor):
        result = applications.set_home_pinned('family_tasks', pinned=True, webspace_id='desk')

    assert result['pinned'] and result['application_ref'] == 'scenario:family_tasks'
    assert reads == [('family_tasks', r.beta.release_digest)]
    assert r.pins.writes[-1] == ('pinned', ['scenario:private', 'scenario:family_tasks'], 'desk')
    assert r.store.read_application_runtime_channel('family_tasks') == r.native


def test_owner_home_targets_read_exact_stable_and_unplaced_beta_without_dashboard(prepared_pins, monkeypatch):
    from adaos.sdk import applications

    r = prepared_pins
    native = r.store.get_application
    definitions = []

    def definition(application_id):
        definitions.append(application_id)
        return native(application_id)

    monkeypatch.setattr(applications, '_service', lambda: SimpleNamespace(store=r.store))
    monkeypatch.setattr(r.store, 'get_application', definition)
    monkeypatch.setattr(r.store, 'get_release', lambda *_: pytest.fail('pin target read hydrated a release'))
    monkeypatch.setattr(applications, 'get_application', lambda *_args, **_kwargs: pytest.fail('pin targets hydrated the Dashboard'))
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:private', 'scenario:family_tasks'])

    for application_id, pinned in (('family_tasks', True), ('stable_pin', False)):
        targets = applications.list_home_targets(application_id)
        target = next(item for item in targets['targets'] if item['webspace_id'] == 'desk')
        assert target['installed'] and target['pinned'] is pinned

    assert definitions == ['family_tasks', 'stable_pin']


def test_native_owner_pin_and_target_read_use_the_exact_current_release(prepared_pins, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.agent_context import get_ctx

    r = prepared_pins
    app = r.store.get_application("stable_pin")
    r.store.save_application(replace(app, revision=app.revision + 1,
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:future_preview"},)),
        expected_revision=app.revision)
    monkeypatch.setattr(get_ctx(), "application_registry_profile_required", True)
    monkeypatch.setattr(applications, "_service", lambda: SimpleNamespace(store=r.store))
    monkeypatch.setattr(applications, "get_application",
                        lambda *_args, **_kwargs: pytest.fail("native Home pin must not hydrate the Dashboard"))
    index.set_workspace_icon_order_overlay("desk", ["scenario:private", "scenario:neighbor"])
    before = r.store.read_application_runtime_channel(app.application_id)

    result = applications.set_home_pinned(app.application_id, pinned=True, webspace_id="desk")
    assert result["application_ref"] == "scenario:stable_screen"
    assert result["application_release_digest"] == r.stable.release_digest
    assert result["pinned"] and result["projection_reconciled"]
    row = index.observe_workspace_manifest("desk")
    assert row.pinned_applications_overlay == ["scenario:private", "scenario:stable_screen"]
    assert row.icon_order_overlay == ["scenario:stable_screen", "scenario:private", "scenario:neighbor"]
    assert applications.list_home_targets(app.application_id)["pinned_webspace_ids"] == ["desk"]
    assert not applications.set_home_pinned(app.application_id, pinned=False, webspace_id="desk")["pinned"]
    row = index.observe_workspace_manifest("desk")
    assert row.pinned_applications_overlay == ["scenario:private"]
    assert row.icon_order_overlay == ["scenario:private", "scenario:neighbor"]
    assert applications.list_home_targets(app.application_id)["pinned_webspace_ids"] == []
    assert r.store.read_application_runtime_channel(app.application_id) == before


def test_single_pin_recognizes_pending_changes_only_on_its_application(prepared_pins):
    r = prepared_pins
    target_id = r.beta.application_id
    original_cut = r.nav.desktop_catalog_cut(space='workspace', application_id=target_id)
    other = r.store.get_application('stable_pin')
    r.nav.begin_definition(other.application_id, replace(other, revision=other.revision + 1))
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable):
        desktop_applications.desktop_application_choices('desk', r.pins.user)

    assert r.nav.desktop_catalog_cut(space='workspace', application_id=target_id) == original_cut
    assert desktop_applications.set_desktop_application_pin('desk', target_id, pinned=True, principal=r.pins.user)['pinned']
    assert r.store.read_application_runtime_channel(target_id) == r.native

    target = r.store.get_application(target_id)
    r.nav.begin_definition(target_id, replace(target, revision=target.revision + 1))
    before = list(r.pins.writes)
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable):
        desktop_applications.set_desktop_application_pin('desk', target_id, pinned=False, principal=r.pins.user)
    assert r.pins.writes == before


def test_native_pin_keeps_a_newer_workspace_edit_in_one_owner_commit(prepared_pins, monkeypatch):
    r = prepared_pins
    service = WebDesktopService()
    monkeypatch.setattr(desktop, 'WebDesktopService', lambda: service)
    monkeypatch.setattr(desktop, 'mutate_live_room', lambda *_args, **_kwargs: True)
    emitted = []
    monkeypatch.setattr(index, '_emit_workspace_event', lambda topic, *_args, **_kwargs: emitted.append(topic))

    def snapshot_with_concurrent_edit(room):
        index.set_workspace_installed_overlay(room, {'apps': ['scenario:private'], 'widgets': ['late-widget']})
        index.set_workspace_pinned_applications_overlay(room, ['scenario:private', 'scenario:late'])
        emitted.clear()
        return old_snapshot

    old_snapshot = SimpleNamespace(pinned_applications=['scenario:private'],
                                   installed=desktop.WebDesktopInstalled(apps=['scenario:private'], widgets=[]))
    monkeypatch.setattr(service, 'get_snapshot', snapshot_with_concurrent_edit)
    pin = desktop_applications.set_desktop_application_pin('desk', r.beta.application_id, pinned=True, principal=r.pins.user)

    assert pin['pinned']
    current = index.get_workspace('desk')
    assert current.pinned_applications_overlay == ['scenario:private', 'scenario:late', 'scenario:family_tasks']
    assert current.installed_overlay['apps'] == ['scenario:private', 'scenario:family_tasks']
    assert current.installed_overlay['widgets'] == ['late-widget']
    assert emitted == ['workspace.manifest.changed']
    assert r.store.read_application_runtime_channel(r.beta.application_id) == r.native
    monkeypatch.setattr(service, 'get_snapshot', lambda _room: old_snapshot)
    emitted.clear()
    desktop_applications.set_desktop_application_pin('desk', r.beta.application_id, pinned=True, principal=r.pins.user)
    assert index.get_workspace('desk') == current
    assert emitted == []


@pytest.fixture
def sdk_pin_batch(prepared_pins, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.agent_context import get_ctx

    r = prepared_pins
    monkeypatch.setattr(get_ctx(), 'application_registry_profile_required', True)
    monkeypatch.setattr(applications, '_service', lambda: SimpleNamespace(store=r.store))
    monkeypatch.setattr(applications, 'get_application',
                        lambda *_args, **_kwargs: pytest.fail('prepared batch pin must not hydrate the Dashboard'))
    for room in ('desk-second', 'desk-untouched'):
        index.ensure_workspace(room)
        index.set_workspace_pinned_applications_overlay(room, ['scenario:neighbor'])
    return r


def test_prepared_owner_home_targets_only_observe_workspace_facts(sdk_pin_batch, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    monkeypatch.setattr(index, 'list_workspaces',
                        lambda: pytest.fail('prepared Home targets must not repair or create Workspaces'))
    version = index.workspace_catalog_version()
    targets = applications.list_home_targets('stable_pin')['targets']
    assert {'desk', 'desk-second', 'desk-untouched'} <= {item['webspace_id'] for item in targets}
    assert index.workspace_catalog_version() == version

    monkeypatch.setattr(type(sdk_pin_batch.nav), 'desktop_launcher_basis', lambda *_args, **_kwargs: None)
    with pytest.raises(NavigationProjectionUnavailable, match='desktop_pin_basis_preparing'):
        applications.list_home_targets('stable_pin')
    assert index.workspace_catalog_version() == version


def test_delegated_home_targets_read_only_pin_eligible_desktops_and_current_release(sdk_pin_batch, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.policy.caller import verified_caller

    r = sdk_pin_batch
    owner, user, policy = r.pins.owner, r.pins.user, r.pins.policy
    read_only = policy.share(owner, 'desk-second', user.actor)
    policy.set_permissions(owner, 'desk-second', read_only['grant_id'], [])
    for room in ('desk', 'desk-second', 'desk-untouched'):
        index.set_workspace_pinned_applications_overlay(room, ['scenario:family_tasks', 'scenario:stable_screen'])
    addresses = []
    original_catalog = index.observe_catalog_manifests

    def observe(requested=None):
        addresses.append(requested)
        return original_catalog(requested)

    monkeypatch.setattr(index, 'observe_catalog_manifests', observe)
    with verified_caller(user.actor):
        assert applications.list_home_targets(r.beta.application_id)['pinned_webspace_ids'] == ['desk']
        assert applications.list_home_targets('stable_pin')['targets'] == []

    original_choice = desktop_applications._current_pin_observation

    def observe_then_revoke(room, principal, *, application_id):
        current = original_choice(room, principal, application_id=application_id)
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision,
                               issuer_ref=owner.actor.ref())
        return current

    monkeypatch.setattr(desktop_applications, '_current_pin_observation', observe_then_revoke)
    with verified_caller(user.actor):
        assert applications.list_home_targets(r.beta.application_id)['targets'] == []
    assert addresses == [('desk',), ('desk',), ('desk',)]
    assert r.pins.writes == []


def test_native_mcp_home_batch_publishes_only_committed_room_changes(sdk_pin_batch, monkeypatch):
    from adaos.services.root_mcp.applications_plane import _handle_set_home_pins

    r = sdk_pin_batch
    app_id, alias = 'stable_pin', 'scenario:stable_screen'
    index.set_workspace_pinned_applications_overlay('desk', ['scenario:private', alias])
    index.set_workspace_icon_order_overlay('desk', [alias, 'scenario:private'])
    untouched = index.get_workspace('desk-untouched')
    native = r.store.read_application_runtime_channel(app_id)
    desktop_service = desktop.WebDesktopService()
    original_snapshot = desktop_service.get_snapshot
    version_at_write = []
    events = []

    def observe_event(topic, row, *, catalog_version):
        events.append((topic, row.workspace_id, catalog_version,
                       index.get_workspace('desk').pinned_applications_overlay,
                       index.get_workspace('desk-second').pinned_applications_overlay))

    def snapshot_with_later_edit(room):
        snapshot = original_snapshot(room)
        if room == 'desk-second':
            index.set_workspace_installed_overlay(room, {'apps': ['scenario:neighbor'], 'widgets': ['new-widget']})
            index.set_workspace_pinned_applications_overlay(room, ['scenario:neighbor', 'scenario:late'])
            index.set_workspace_icon_order_overlay(room, ['scenario:late', 'scenario:neighbor'])
            events.clear()
            version_at_write.append(index.workspace_catalog_version())
        return snapshot

    monkeypatch.setattr(index, '_emit_workspace_event', observe_event)
    monkeypatch.setattr(desktop_service, 'get_snapshot', snapshot_with_later_edit)
    args = {'application_id': app_id, 'webspace_ids': ['desk-second']}
    result = _handle_set_home_pins(args, dry_run=False)['home_targets']

    assert {item['webspace_id']: (item['pinned'], item['application_ref']) for item in result['changed']} == {
        'desk': (False, alias), 'desk-second': (True, alias),
    }
    assert {item['application_release_digest'] for item in result['changed']} == {r.stable.release_digest}
    version = version_at_write[0] + 1
    expected_order = ['scenario:neighbor', 'scenario:late', alias]
    assert len(events) == 2
    assert {room for _, room, *_ in events} == {'desk', 'desk-second'}
    assert all(topic == 'workspace.manifest.changed' and seq == version and
               source == ['scenario:private'] and target == expected_order
               for topic, _, seq, source, target in events)
    second = index.get_workspace('desk-second')
    assert second.installed_overlay['widgets'] == ['new-widget']
    assert second.icon_order_overlay == [alias, 'scenario:late', 'scenario:neighbor']
    assert index.get_workspace('desk').icon_order_overlay == ['scenario:private']
    assert index.get_workspace('desk-untouched') == untouched
    assert r.store.read_application_runtime_channel(app_id) == native

    events.clear()
    r.pins.writes.clear()
    retry = _handle_set_home_pins(args, dry_run=False)['home_targets']
    assert retry['changed'] == []
    assert events == r.pins.writes == []
    assert index.workspace_catalog_version() == version


def test_mcp_home_contract_describes_current_and_preview_receipts(sdk_pin_batch):
    from jsonschema import Draft202012Validator

    from adaos.services.root_mcp import applications_plane as mcp

    schemas = {contract.id: contract.output_schema['properties']['result'] for contract in mcp.contracts()}
    app = {'application_id': 'stable_pin'}
    cases = (
        ('list_home_targets', mcp._handle_list_home_targets, app, False),
        ('set_home_pin', mcp._handle_set_home_pin, {**app, 'webspace_id': 'desk', 'pinned': True}, True),
        ('set_home_pin', mcp._handle_set_home_pin, {**app, 'webspace_id': 'desk', 'pinned': True}, False),
        ('set_home_pins', mcp._handle_set_home_pins, {**app, 'webspace_ids': ['desk']}, True),
        ('set_home_pins', mcp._handle_set_home_pins, {**app, 'webspace_ids': ['desk']}, False),
    )
    for tool, handler, args, preview in cases:
        result = handler(args, dry_run=preview)
        schema = schemas[f'applications.{tool}']
        Draft202012Validator(schema).validate(result)
    assert result['home_targets']['changed'] == []


def test_native_home_batch_rolls_back_if_the_second_overlay_write_fails(sdk_pin_batch, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.agent_context import get_ctx

    rooms = [row['webspace_id'] for row in applications.list_home_targets('stable_pin')['targets']
             if row['webspace_id'] in {'desk', 'desk-second'}]
    before = {room: index.get_workspace(room) for room in rooms}
    version = index.workspace_catalog_version()
    events = []
    monkeypatch.setattr(index, '_emit_workspace_event', lambda *args, **kwargs: events.append(args))
    with get_ctx().sql.connect() as con:
        con.execute(f"""
            CREATE TRIGGER reject_second_pin BEFORE UPDATE OF ui_overlay_json ON y_workspaces
            WHEN NEW.workspace_id = '{rooms[1]}'
            BEGIN SELECT RAISE(ABORT, 'second pin overlay rejected'); END
        """)
        con.commit()

    with pytest.raises(sqlite3.IntegrityError, match='second pin overlay rejected'):
        applications.set_home_pinned_many('stable_pin', webspace_ids=rooms)

    assert {room: index.get_workspace(room) for room in rooms} == before
    assert index.workspace_catalog_version() == version
    assert events == sdk_pin_batch.pins.writes == []


def test_native_home_batch_rechecks_delegated_permission_after_all_reads(sdk_pin_batch, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.policy.caller import verified_caller

    r = sdk_pin_batch
    owner, user, policy = r.pins.owner, r.pins.user, r.pins.policy
    rooms = [row['webspace_id'] for row in applications.list_home_targets(r.beta.application_id)['targets']
             if row['webspace_id'] in {'desk', 'desk-second'}]
    grant = policy.share(owner, 'desk-second', user.actor)
    policy.set_permissions(owner, 'desk-second', grant['grant_id'], ['desktop.applications.pin'])
    first_grant = r.pins.grant if rooms[0] == 'desk' else grant
    desktop_service = desktop.WebDesktopService()
    original_snapshot = desktop_service.get_snapshot

    def snapshot_with_revocation(room):
        snapshot = original_snapshot(room)
        if room == rooms[1]:
            policy.revoke(owner, rooms[0], first_grant['grant_id'])
        return snapshot

    monkeypatch.setattr(desktop_service, 'get_snapshot', snapshot_with_revocation)
    before = {room: index.get_workspace(room) for room in rooms}
    with verified_caller(user.actor), pytest.raises(CallerAccessDenied):
        applications.set_home_pinned_many(r.beta.application_id, webspace_ids=rooms)
    assert {room: index.get_workspace(room) for room in rooms} == before
    assert r.pins.writes == []
    assert r.store.read_application_runtime_channel(r.beta.application_id) == r.native


@pytest.mark.parametrize('error,expected_attempts', [
    ('sidecar_authority_update_409', 2),
    ('sidecar_authority_mutation_outcome_unknown:TimeoutError', 1),
])
def test_pin_projection_rebases_only_a_rejected_sidecar_update(prepared_pins, monkeypatch, error, expected_attempts):
    from contextlib import asynccontextmanager
    from y_py import YDoc
    from adaos.services.yjs.sidecar_authority import SidecarYjsAuthorityError

    r = prepared_pins
    service = WebDesktopService()
    monkeypatch.setattr(desktop, 'WebDesktopService', lambda: service)
    monkeypatch.setattr(desktop, 'mutate_live_room', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(service, 'get_snapshot', lambda _room: SimpleNamespace(
        pinned_applications=['scenario:private'], installed=desktop.WebDesktopInstalled(apps=['scenario:private'], widgets=[])))
    attempts = []

    @asynccontextmanager
    async def open_doc(room, **_kwargs):
        doc = YDoc()
        yield doc
        projected = desktop.effective_branch(doc, 'data', 'desktop')
        attempts.append(projected['pinnedApplications'])
        if len(attempts) == 1:
            index.set_workspace_pinned_applications_overlay(room, [*attempts[0], 'scenario:late'])
            raise SidecarYjsAuthorityError(error)

    monkeypatch.setattr(desktop, 'async_get_ydoc', open_doc)
    choice = desktop_applications.set_desktop_application_pin('desk', r.beta.application_id, pinned=True, principal=r.pins.user)

    assert choice['pinned']
    assert len(attempts) == expected_attempts
    assert attempts[0] == ['scenario:private', 'scenario:family_tasks']
    current = index.get_workspace('desk').pinned_applications_overlay
    assert current == [*attempts[0], 'scenario:late']
    if expected_attempts == 2:
        assert attempts[-1] == current


def test_prepared_pin_basis_dirty_or_changed_refuses_before_effect(prepared_pins, monkeypatch):
    r = prepared_pins
    intent = r.nav.begin_selection(r.native, r.nav.prepare_selection_interface(r.native))
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_catalog_projection_pending'):
        desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert r.pins.writes == []
    r.nav.finish_selection(intent, r.native, r.nav.prepare_selection_interface(r.native), transition_pending=False)
    assert r.nav.desktop_launcher_basis(space='workspace', webspace_id='desk') is not None
    original_get_release = r.store.get_release
    changed = False

    def changed_definition(app_id, digest):
        nonlocal changed
        value = original_get_release(app_id, digest)
        if app_id == 'family_tasks' and not changed:
            changed = True
            app = r.store.get_application(app_id)
            r.store.save_application(replace(app, display={'title': 'Changed'}, revision=app.revision+1),
                                     expected_revision=app.revision)
        return value

    monkeypatch.setattr(r.store, 'get_release', changed_definition)
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_basis_changed'):
        desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert changed and r.pins.writes == []
    assert r.store.read_application_runtime_channel('family_tasks') == r.native


def test_prepared_pin_basis_still_rechecks_actual_installation_and_desktop_access(prepared_pins, monkeypatch):
    r = prepared_pins
    original_installation = r.store.get_installation
    with monkeypatch.context() as m:
        m.setattr(r.store, 'get_installation', lambda app_id: replace(
            value := original_installation(app_id), revision=value.revision+1))
        with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_installation_changed'):
            desktop_applications.desktop_application_choices('desk', r.pins.owner)
    original_get_release = r.store.get_release
    revoked = False

    def revoked_access(app_id, digest):
        nonlocal revoked
        value = original_get_release(app_id, digest)
        if not revoked:
            r.pins.policy.revoke(r.pins.owner, 'desk', r.pins.grant['grant_id'])
            revoked = True
        return value

    monkeypatch.setattr(r.store, 'get_release', revoked_access)
    with pytest.raises(CallerAccessDenied):
        desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert revoked and r.pins.writes == []


@pytest.mark.parametrize('changed', ['launcher', 'capability', 'application_grant', 'trial_expiry'])
def test_prepared_pin_command_rechecks_after_the_current_overlay_read(prepared_pins, monkeypatch, changed):
    r = prepared_pins
    fake_desktop = desktop.WebDesktopService()
    original_snapshot = fake_desktop.get_snapshot

    def changed_snapshot(room):
        value = original_snapshot(room)
        if changed == 'launcher':
            app = r.store.get_application('family_tasks')
            r.store.save_application(replace(app, display={'title': 'Changed'}, revision=app.revision+1),
                                     expected_revision=app.revision)
        elif changed == 'capability':
            r.pins.policy.set_permissions(r.pins.owner, 'desk', r.pins.grant['grant_id'], [])
        elif changed == 'application_grant':
            r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision,
                                   issuer_ref=r.pins.owner.actor.ref())
        else:
            r.activation.save({**r.fact, 'expires_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()})
        return value

    monkeypatch.setattr(fake_desktop, 'get_snapshot', changed_snapshot)
    if changed == 'launcher':
        with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_basis_changed'):
            desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    else:
        with pytest.raises(CallerAccessDenied):
            desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert r.pins.writes == []
    assert r.store.read_application_runtime_channel('family_tasks') == r.native


def test_prepared_pin_missing_exact_release_is_unavailable_not_a_pin_effect(prepared_pins, monkeypatch):
    r = prepared_pins
    def missing(*_):
        raise FileNotFoundError('private fixture path')
    monkeypatch.setattr(r.store, 'get_release', missing)
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_native_fact_unavailable'):
        desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert r.pins.writes == []


def test_active_unprepared_pin_basis_does_not_scan_the_native_catalog(prepared_pins):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    r = prepared_pins
    ApplicationRegistryProjection(r.store.state_dir).start_epoch(runtime_instance_id='pin-preparing-fixture')
    assert r.nav.interactive_navigation_readiness() == 'preparing'
    with pytest.raises(desktop_applications.DesktopPinChoicesUnavailable, match='desktop_pin_basis_preparing'):
        desktop_applications.set_desktop_application_pins('desk', ['family_tasks'], r.pins.user)
    assert r.pins.writes == []


def test_checklist_does_not_offer_a_scenario_missing_from_the_selected_release(pins):
    pins.store.get_release('allowed', 'allowed').project_release.components = ()
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []
