import time

import pytest

from adaos.domain.personalization_access import Grant, GrantConstraint, Membership, ScopeRef, SessionKey, SubjectRef
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
from adaos.services.policy.caller import CallerAccessDenied


@pytest.fixture
def policy(tmp_path):
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / 'access.json'),
                                        owner=SubjectRef('user', 'owner'))
    return DesktopAccessService(access, subnet_id='subnet-a')


def principal(name):
    return DesktopPrincipal(SubjectRef('user', name))


def test_current_attachment_manifest_reuses_exact_owner_row_without_separate_existence(policy, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from adaos.services.personalization_access import PersonalizationAccessError
    from adaos.services.workspaces import index

    row = SimpleNamespace(workspace_id="desktop-a")
    reads = []
    def observe(target):
        reads.append(target)
        if target == "unavailable":
            raise sqlite3.OperationalError("fixture unavailable catalog")
        return row if target == row.workspace_id else None
    monkeypatch.setattr(index, "observe_workspace_manifest", observe)
    monkeypatch.setattr(index, "workspace_exists", lambda *_: pytest.fail("duplicated row existence check"))
    assert policy.require_attachment_manifest(principal("owner"), row.workspace_id) is row
    with pytest.raises(CallerAccessDenied):
        policy.require_attachment_manifest(principal("visitor"), row.workspace_id)
    assert reads == [row.workspace_id]
    with pytest.raises(CallerAccessDenied):
        policy.require_attachment_manifest(principal("owner"), "missing")
    with pytest.raises(PersonalizationAccessError, match="workspace_catalog_unavailable"):
        policy.require_attachment_manifest(principal("owner"), "unavailable")


@pytest.mark.parametrize('role', ['owner', 'co_owner', 'admin'])
def test_builtin_administrators_manage_desktops_and_sharing(policy, role):
    actor = principal(role + '-user')
    policy.access.put_membership(Membership(subject=actor.actor, scope=ScopeRef('subnet', 'subnet-a'), role=role))
    policy.require(actor, 'desktop-a', administer=True)
    grant = policy.share(actor, 'desktop-a', principal('visitor').actor)
    policy.require(principal('visitor'), 'desktop-a')
    policy.revoke(actor, 'desktop-a', grant['grant_id'])
    assert not policy.allowed(principal('visitor'), 'desktop-a')


def test_shared_participant_gets_only_admitted_catalog_and_no_system_rights(policy):
    visitor = principal('visitor')
    policy.share(principal('owner'), 'desktop-b', visitor.actor)
    catalog = policy.filter_catalog(visitor, [{'id': 'desktop-a', 'title': 'private'}, {'id': 'desktop-b'}])
    assert len(catalog) == 1 and catalog[0]['id'] == 'desktop-b' and not catalog[0]['can_administer']
    assert not any(catalog[0]['permissions'].values())
    assert catalog[0]['personalization_scope'] == 'user:visitor'
    policy.require(visitor, 'desktop-b')
    with pytest.raises(CallerAccessDenied):
        policy.require(visitor, 'desktop-a')
    with pytest.raises(CallerAccessDenied):
        policy.require(visitor, 'desktop-b', administer=True)
    with pytest.raises(CallerAccessDenied):
        policy.share(visitor, 'desktop-b', principal('other').actor)


def test_owner_limits_narrow_broad_membership_and_survive_store_reopen(policy):
    visitor = principal('visitor')
    policy.access.put_membership(Membership(subject=visitor.actor, scope=ScopeRef('subnet', 'subnet-a'), role='member'))
    assert policy.allowed(visitor, 'desktop-a')
    policy.set_allowed_desktops(principal('owner'), visitor.actor, ['desktop-b'])
    reopened = DesktopAccessService(PersonalizationAccessService(PersonalizationAccessStore(policy.access.store.path),
                                    owner=policy.access.owner), subnet_id='subnet-a')
    assert not reopened.allowed(visitor, 'desktop-a')
    assert reopened.allowed(visitor, 'desktop-b')


def test_revocation_invalidates_linked_membership_instead_of_leaving_another_authority(policy):
    visitor = principal('visitor')
    grant = policy.share(principal('owner'), 'desktop-b', visitor.actor)
    policy.access.put_membership(Membership(subject=visitor.actor, scope=ScopeRef('webspace', 'desktop-b'),
                                          role='admin', grant_id='membership:' + grant['grant_id']))
    assert policy.allowed(visitor, 'desktop-b')
    assert not policy.allowed(visitor, 'desktop-b', administer=True)
    policy.revoke(principal('owner'), 'desktop-b', grant['grant_id'])
    assert not policy.allowed(visitor, 'desktop-b')


def test_desktop_policy_observes_only_its_subjects_in_each_committed_read(policy, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    visitor = principal('visitor')
    outsider = principal('outsider')
    owner = principal('owner')
    policy.access.put_session(SessionKey(session_id='visit', key_id='key', subject=visitor.actor))
    session = DesktopPrincipal(SubjectRef('session', 'visit'))
    for member, room in ((visitor, 'desktop-b'), (outsider, 'desktop-a')):
        grant = policy.share(owner, room, member.actor)
        policy.access.put_membership(Membership(subject=member.actor, scope=ScopeRef('webspace', room),
                                                role='member', grant_id='membership:' + grant['grant_id']))
        if member == visitor:
            visitor_grant_id = grant['grant_id']
    policy.access.store.put_grant(Grant(grant_id='session-projection', subject=session.actor,
        scope=ScopeRef('webspace', 'desktop-c'), capabilities=('workspace.read',)))
    store = policy.access.store
    writer = PersonalizationAccessStore(store.path)
    linked_grants = []
    get_grant = store.get_grant

    def observe_link(grant_id):
        linked_grants.append(grant_id)
        return get_grant(grant_id)

    monkeypatch.setattr(store, 'get_grant', observe_link)
    assert policy.catalog_scope(session) == ('desktop-b', 'desktop-c')
    assert linked_grants == [visitor_grant_id]

    with ThreadPoolExecutor(max_workers=1) as pool, store.read_batch():
        assert policy.catalog_scope(session) == ('desktop-b', 'desktop-c')
        pool.submit(writer.update_grant, visitor_grant_id, {'status': 'revoked'}).result(timeout=8)
        assert policy.catalog_scope(session) == ('desktop-b', 'desktop-c')
    assert policy.catalog_scope(session) == ('desktop-c',)
    assert not policy.allowed(session, 'desktop-b')


def test_other_subnet_and_expired_grants_cannot_admit_or_administer(policy):
    visitor = principal('visitor')
    policy.access.put_membership(Membership(subject=visitor.actor, scope=ScopeRef('subnet', 'other-subnet'), role='owner'))
    policy.access.put_grant(Grant(grant_id='expired', subject=visitor.actor, scope=ScopeRef('webspace', 'desktop-a'),
                                 role='admin', constraints=GrantConstraint(expires_at=time.time() - 1)))
    assert not policy.allowed(visitor, 'desktop-a')
    assert not policy.allowed(visitor, 'desktop-a', administer=True)


def test_desktop_invite_never_inherits_system_role_and_credential_revokes_with_session(policy):
    access = policy.access
    access.create_targeted_invite_link(invite_id='invite-b', scope=ScopeRef('webspace', 'desktop-b'), role='admin',
                                      issued_by=access.owner, profile_hint=None, expires_at=time.time() + 3600)
    visitor = principal('visitor')
    access.claim_invite('invite-b', accepted_by=visitor.actor, session_id='session-b')
    session = DesktopPrincipal(SubjectRef('session', 'session-b'), 'session-b')
    policy.require(session, 'desktop-b')
    assert not policy.allowed(session, 'desktop-b', administer=True)
    assert access.evaluate(actor=visitor.actor, action='memberships.grant', scope=ScopeRef('webspace', 'desktop-b')).decision == 'deny'
    credential = policy.issue_credential(session)
    assert policy.authenticate(credential['access_token']).actor == session.actor
    access.revoke_session('session-b', actor=access.owner)
    with pytest.raises(CallerAccessDenied):
        policy.authenticate(credential['access_token'])


def test_credential_cannot_be_replaced_by_session_id_or_another_secret(policy):
    policy.access.put_session(SessionKey(session_id='session-b', key_id='key', subject=principal('visitor').actor))
    session = DesktopPrincipal(SubjectRef('session', 'session-b'), 'session-b')
    token = policy.issue_credential(session)['access_token']
    with pytest.raises(CallerAccessDenied):
        policy.authenticate('session-b')
    with pytest.raises(CallerAccessDenied):
        policy.authenticate(token[:-1] + ('A' if token[-1] != 'A' else 'B'))


def test_delegated_rename_is_enforced_on_transport_commands_and_sdk(policy, monkeypatch):
    from adaos.services import personalization_runtime
    from adaos.services.desktop_access import require_desktop_command
    from adaos.services.policy.caller import verified_caller
    from adaos.services.scenario.webspace_runtime import WebspaceService
    monkeypatch.setattr(personalization_runtime, 'personalization_access_service', lambda *_: policy.access)
    visitor = principal('visitor')
    grant = policy.share(principal('owner'), 'desktop-b', visitor.actor)
    policy.set_permissions(principal('owner'), 'desktop-b', grant['grant_id'], ['desktop.rename'])
    require_desktop_command('desktop.webspace.rename', {'title': 'New'}, 'desktop-b', visitor)
    require_desktop_command('desktop.webspace.update', {'title': 'New'}, 'desktop-b', visitor)
    for payload in [{'title': 'Bad', 'home_scenario': 'other'}, {'title': 'Bad', 'id': 'desktop-a'}]:
        with pytest.raises(CallerAccessDenied):
            require_desktop_command('desktop.webspace.update', payload, 'desktop-b', visitor)
    with verified_caller(visitor.actor, ScopeRef('webspace', 'desktop-b')):
        WebspaceService()._require_system_access('desktop-b', capability='desktop.rename')
        with pytest.raises(CallerAccessDenied):
            WebspaceService()._require_system_access('desktop-b')
    policy.set_permissions(principal('owner'), 'desktop-b', grant['grant_id'], [])
    with pytest.raises(CallerAccessDenied):
        require_desktop_command('desktop.webspace.rename', {'title': 'New'}, 'desktop-b', visitor)


def test_linked_membership_cannot_retain_revoked_delegation(policy, monkeypatch):
    visitor = principal('visitor')
    grant = policy.share(principal('owner'), 'desktop-b', visitor.actor)
    policy.set_permissions(principal('owner'), 'desktop-b', grant['grant_id'], ['desktop.rename'])
    policy.access.put_membership(Membership(subject=visitor.actor, scope=ScopeRef('webspace', 'desktop-b'),
        role='member', grant_id='membership:' + grant['grant_id']))
    membership = policy.access.store.iter_memberships()[0]
    monkeypatch.setattr(policy.access.store, 'iter_memberships',
                        lambda: [{**membership, 'capabilities': ['desktop.rename']}])
    assert policy.allowed(visitor, 'desktop-b', capability='desktop.rename')
    policy.set_permissions(principal('owner'), 'desktop-b', grant['grant_id'], [])
    assert not policy.allowed(visitor, 'desktop-b', capability='desktop.rename')


def test_endpoint_settings_are_readonly_except_the_delegated_own_name(policy, monkeypatch):
    from adaos.domain.personalization_access import DeviceKey
    from adaos.services import device_access, personalization_runtime
    from adaos.services.policy.caller import verified_caller
    monkeypatch.setattr(personalization_runtime, 'personalization_access_service', lambda *_: policy.access)
    visitor = principal('visitor')
    grant = policy.share(principal('owner'), 'desktop-b', visitor.actor)
    policy.set_permissions(principal('owner'), 'desktop-b', grant['grant_id'], ['endpoint.rename'])
    policy.access.store.put_device_key(DeviceKey(user_id='visitor', device_id='own', key_id='key', public_key_ref='public'))
    policy.access.put_session(SessionKey(session_id='session', key_id='key', subject=visitor.actor, device_id='own'))
    settings = {'name': {'save': {'enabled': True}, 'policy': {'can_edit': True}},
                'device_name': {'save': {'enabled': True}}, 'detach': {'enabled': True}}
    with verified_caller(SubjectRef('session', 'session'), ScopeRef('webspace', 'desktop-b')):
        own = device_access._settings_permissions(settings, 'browser:own')
        other = device_access._settings_permissions(settings, 'browser:other')
        device_access._authorize_device_change('browser:own', endpoint_only=True)
        with pytest.raises(CallerAccessDenied):
            device_access._authorize_device_change('browser:other', endpoint_only=True)
    assert own['name']['save']['enabled'] and own['name']['policy']['can_edit']
    assert not own['device_name']['save']['enabled'] and not own['detach']['enabled']
    assert not other['name']['save']['enabled']
    assert settings['detach']['enabled']  # The shared schema itself was not changed.


@pytest.mark.parametrize(('operation', 'args'), [
    ('rename_browser_device_name', ('browser:own', 'Device')),
    ('assign_browser_parent_device', ('browser:own', 'member:node')),
    ('add_device_alias', ('browser:own', 'Alias')),
    ('set_device_lifetime', ('browser:own', '1d')),
    ('detach_device', ('browser:own',)), ('deny_device', ('browser:own',)),
    ('adopt_device', ('browser:own',)), ('identify_device', ('browser:own',)),
])
def test_device_administration_cannot_be_called_by_a_desktop_participant(policy, monkeypatch, operation, args):
    from adaos.services import device_access, personalization_runtime
    from adaos.services.policy.caller import verified_caller
    monkeypatch.setattr(personalization_runtime, 'personalization_access_service', lambda *_: policy.access)
    policy.share(principal('owner'), 'desktop-b', principal('visitor').actor)
    with verified_caller(principal('visitor').actor, ScopeRef('webspace', 'desktop-b')):
        with pytest.raises(CallerAccessDenied):
            getattr(device_access, operation)(*args)
