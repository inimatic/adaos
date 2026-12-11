from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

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
        project_release=SimpleNamespace(catalog={})) for name in ['allowed', 'private', 'removed']}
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
    fake_service = SimpleNamespace(get_snapshot=lambda _: snapshot,
        set_installed_with_live_room=lambda data, host: writes.append(('installed', data, host)),
        set_pinned_applications_with_live_room=lambda data, host: writes.append(('pinned', data, host)))
    monkeypatch.setattr(desktop, 'WebDesktopService', lambda: fake_service)
    return SimpleNamespace(owner=owner, user=user, policy=policy, grant=grant, grants=grants, writes=writes, store=store)


def test_choices_are_installed_and_authorized_for_the_current_subject(pins):
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.user)] == ['allowed']
    assert [item['application_id'] for item in desktop_applications.desktop_application_choices('desk', pins.owner)] == ['allowed', 'private']


def test_pin_aliases_and_title_follow_the_exact_release_not_the_dev_definition(pins):
    frozen = pins.store.get_release('allowed', 'allowed').project_release
    frozen.catalog['title'] = 'Frozen edition'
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


def test_checklist_does_not_offer_a_scenario_missing_from_the_selected_release(pins):
    pins.store.release_has_component = lambda *_, **__: False
    assert desktop_applications.desktop_application_choices('desk', pins.user) == []
