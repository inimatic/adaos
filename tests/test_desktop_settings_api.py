import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import node_api, personalization
from adaos.domain.personalization_access import ScopeRef, SessionKey, SubjectRef
from adaos.services import desktop_applications, personalization_runtime
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.node_config import NodeConfig
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
from adaos.services.workspaces import index


@pytest.fixture
def desktop_api(tmp_path, monkeypatch):
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path/'access.json'), owner=SubjectRef('user','owner'))
    monkeypatch.setattr(personalization_runtime,'personalization_access_service',lambda *_:access)
    monkeypatch.setattr(personalization_runtime,'current_user_id',lambda *_:'owner')
    config = NodeConfig(node_id='hub', subnet_id='sn_test', role='hub', zone_id='ru')
    monkeypatch.setattr(node_api,'load_config',lambda:config)
    monkeypatch.setattr(personalization,'load_config',lambda **_:config)
    monkeypatch.setenv('ADAOS_TOKEN','test-owner')
    for desktop in ['a','b']:
        index.ensure_workspace(desktop)
    policy = DesktopAccessService(access)
    visitor = SubjectRef('user','visitor')
    policy.share(DesktopPrincipal(access.owner),'b',visitor)
    access.put_session(SessionKey(session_id='visitor-session',key_id='test',subject=visitor,expires_at=time.time()+3600))
    credential=policy.issue_credential(DesktopPrincipal(SubjectRef('session','visitor-session'),'visitor-session'))['access_token']
    app=FastAPI()
    app.include_router(node_api.router,prefix='/api/node')
    app.include_router(personalization.router,prefix='/api')
    with TestClient(app) as client:
        yield client,policy,{'X-AdaOS-Token':'test-owner'},{'X-AdaOS-Desktop-Credential':credential}


def test_participant_cannot_read_or_mutate_desktop_administration(desktop_api):
    client,_,owner,guest=desktop_api
    for path in ['/yjs/home-applications?webspace_id=b','/yjs/webspaces/b/access']:
        assert client.get('/api/node'+path,headers=guest).status_code==403
        assert client.get('/api/node'+path,headers=owner).status_code==200
    assert client.post('/api/node/yjs/webspaces/b/access/invites',json={},headers=guest).status_code==403
    assert client.post('/api/node/yjs/webspaces/b/access/invites/revoke',json={'invite_id':'x'},headers=guest).status_code==403


def test_desktop_access_inventory_and_revoke_stay_within_target_scope(desktop_api):
    client,policy,owner,_=desktop_api
    policy.share(DesktopPrincipal(policy.access.owner),'a',SubjectRef('user','private'))
    view=client.get('/api/node/yjs/webspaces/b/access',headers=owner).json()
    assert all(item['scope']=={'kind':'webspace','id':'b'} for item in view['grants'])
    response=client.post('/api/node/yjs/webspaces/b/access/invites',json={},headers=owner)
    assert response.status_code==200
    invite=response.json()['invite']
    assert invite['scope']=={'kind':'webspace','id':'b'}
    assert client.post('/api/node/yjs/webspaces/a/access/invites/revoke',json={'invite_id':invite['invite_id']},headers=owner).status_code==403
    listed=client.get('/api/node/yjs/webspaces/b/access',headers=owner).json()['invites']
    assert any(item['invite_id']==invite['invite_id'] for item in listed)
    assert client.post('/api/node/yjs/webspaces/b/access/invites/revoke',json={'invite_id':invite['invite_id']},headers=owner).status_code==200
    assert policy.access.store.get_invite(invite['invite_id'])['status']=='revoked'


@pytest.mark.parametrize(('role', 'session_seconds', 'client_host'), [
    ('guest', 900, 'dev2027.inimatic.com'), ('member', 14400, 'inimatic.com'),
])
def test_desktop_invite_routes_through_subnet_and_applies_role_and_session_duration(desktop_api, monkeypatch, role, session_seconds, client_host):
    from dataclasses import replace
    from adaos.services.agent_context import get_ctx

    ctx = get_ctx()
    monkeypatch.setattr(ctx, 'settings', replace(ctx.settings, app_base=f'https://{client_host}'))
    client, policy, owner, _ = desktop_api
    settings_path = '/api/node/yjs/webspaces/b/access/invites'
    response = client.post(
        'http://localhost:8777' + settings_path + '?zone=lo',
        json={'role': role, 'ttl_seconds': 60, 'session_ttl_seconds': session_seconds},
        headers={**owner, 'Origin': 'http://localhost:8100', 'X-AdaOS-Zone': 'lo'},
    )
    assert response.status_code == 200
    invite = response.json()['invite']
    assert invite['kind'] == 'desktop_join_link'
    url = urlsplit(invite['claim_url'])
    assert (url.scheme, url.netloc, url.path) == ('https', client_host, '/')
    assert parse_qs(url.query) == {
        'adaos_invite': [invite['invite_id']], 'adaos_hub_base': ['https://ru.api.inimatic.com/hubs/sn_test'],
        'subnet_id': ['sn_test'], 'webspace_id': ['b'], 'zone': ['ru'], 'try_local_hub': ['0'],
    }

    invite_path = '/api/personalization/invites/' + invite['invite_id']
    preview = client.get(invite_path + '/preview').json()['preview']
    assert preview['kind'] == 'guest_join_link'
    assert preview['scope'] == {'kind': 'webspace', 'id': 'b'}
    assert (preview['subnet_id'], preview['zone'], preview['hub_base']) == (
        'sn_test', 'ru', 'https://ru.api.inimatic.com/hubs/sn_test',
    )
    assert preview['role'] == role
    assert preview['session_ttl_seconds'] == session_seconds
    listed = client.get('/api/personalization/invites', headers=owner).json()['invites']
    listed_invite = next(item for item in listed if item['invite_id'] == invite['invite_id'])
    assert listed_invite['claim_url'] == invite['claim_url']
    assert listed_invite['kind'] == 'guest_join_link'
    assert listed_invite['role'] == role
    response = client.post(invite_path + '/claim', json={'device_name': 'Phone'})
    assert response.status_code == 200
    claim = response.json()
    assert claim['invite']['kind'] == preview['kind']
    assert claim['invite']['role'] == role
    credential = claim['desktop_credential']
    assert credential['expires_at'] == pytest.approx(claim['invite']['accepted_at'] + session_seconds, abs=0.1)
    assert credential['expires_at'] > invite['expires_at']
    principal = policy.authenticate(credential['access_token'])
    assert policy.allowed(principal, 'b')
    assert not policy.allowed(principal, 'a')
    assert not policy.allowed(principal, 'b', administer=True)
    assert policy.access.evaluate(actor=principal.actor, action='devices.add.self',
                                  scope=ScopeRef('webspace', 'b')).decision == 'deny'
    headers = {'X-AdaOS-Desktop-Credential': credential['access_token']}
    profile = client.get('/api/personalization/current-user/header-settings', headers=headers)
    assert profile.status_code == 200
    assert profile.json()['settings']['role_status']['value'] == role
    assert client.post(invite_path + '/claim', json={}).status_code == 409
    if role == 'member':
        response = client.post(invite_path + '/guest-sessions/revoke', json={}, headers=owner)
    else:
        response = client.post(settings_path + '/revoke', json={'invite_id': invite['invite_id']}, headers=owner)
    assert response.status_code == 200
    assert client.get('/api/personalization/current-user/header-settings', headers=headers).status_code == 401


@pytest.mark.parametrize('payload', [{'role': 'admin'}, {'session_ttl_seconds': 0}, {'session_ttl_seconds': 86401}])
def test_rejects_unsupported_desktop_invite_roles_and_durations(desktop_api, payload):
    client, policy, owner, _ = desktop_api
    response = client.post('/api/node/yjs/webspaces/b/access/invites', json=payload, headers=owner)
    assert response.status_code == 422
    assert not policy.access.store.iter_invites()


def test_home_choices_use_subnet_installation_identity_not_node_inventory(monkeypatch):
    apps=[SimpleNamespace(application_id=key,slug=key,display={'title':key},entrypoints=[{'entrypoint_id':'main','presentation_ref':'scenario:'+key}])
          for key in ['installed','removed','not-installed']]
    installations = {
        'installed': SimpleNamespace(application_id='installed', status='active', installed_release_digest='digest'),
        'removed': SimpleNamespace(application_id='removed', status='removed'),
    }

    def get_installation(application_id):
        if application_id not in installations:
            raise FileNotFoundError(application_id)
        return installations[application_id]

    store=SimpleNamespace(list_applications=lambda:pytest.fail('Home must not scan unrelated definitions'),
      get_application=lambda key: next(app for app in apps if app.application_id == key),
      get_verified_release_projection=lambda key, digest, **kwargs: {
          'entrypoint_status': 'exact', 'entrypoints': [{'entrypoint_id': 'main', 'presentation_ref': 'scenario:frozen'}],
          'component_keys': [('scenario', 'frozen')], 'catalog': {'title': 'Frozen edition'}},
      get_installation=get_installation, list_installations=lambda: list(installations.values()),
      list_runtime_selections=lambda:pytest.fail('Home must not scan runtime selections for unrelated desktops'))
    monkeypatch.setattr(desktop_applications,'get_application_service',lambda _:SimpleNamespace(store=store))
    items=desktop_applications.home_applications()
    assert [item['application_id'] for item in items]==['core:desktop','installed']
    assert items[1]['scenario_id'] == 'frozen'
    assert items[1]['title'] == 'Frozen edition'
    assert all('node_id' not in item for item in items)
    monkeypatch.setattr(store, 'list_installations', lambda: pytest.fail('A selected Home is an exact installation read'))
    assert desktop_applications.resolve_home_application('core:desktop') == items[0]
    assert desktop_applications.resolve_home_application('installed') == items[1]
    with pytest.raises(ValueError, match='home_application_unavailable'):
        desktop_applications.resolve_home_application('not-installed')
    with pytest.raises(ValueError, match='home_application_unavailable'):
        desktop_applications.resolve_home_application('removed')


def test_serving_home_choices_follow_prepared_installed_editions(desktop_api, tmp_path, monkeypatch):
    from dataclasses import replace

    from adaos.services.agent_context import get_ctx
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application, installation, release, selection

    client, _, owner, guest = desktop_api
    state = tmp_path / "home-applications"
    store = ApplicationStore(state)
    navigation = ApplicationRegistryProjection(state).navigation
    path = "/api/node/yjs/home-applications?webspace_id=b"
    monkeypatch.setattr(get_ctx(), "application_registry_profile_required", True, raising=False)
    monkeypatch.setattr(desktop_applications, "_application_state_dir", lambda _: state)
    monkeypatch.setattr(ApplicationStore, "list_installations",
                        lambda *_: pytest.fail("Serving Home must not scan native installation records"))

    unavailable = client.get(path, headers=owner)
    assert unavailable.status_code == 409
    assert unavailable.json()["detail"]["reason_code"] == "home_application_catalog_preparing"
    assert client.get(path, headers=guest).status_code == 403

    current_app = store.save_application(application("current", "mutable_dev"), expected_revision=0)
    legacy_app = store.save_application(application("legacy", "legacy_home"), expected_revision=0)
    removed_app = store.save_application(application("removed", "retired_home"), expected_revision=0)
    stable = store.put_release(release(current_app, "stable_home"))
    beta = store.put_release(release(current_app, "beta_home", version="2.0.0"))
    legacy = store.put_release(release(legacy_app, "legacy_home", declared=False))
    removed = store.put_release(release(removed_app, "retired_home"))
    native_installation = installation(stable, status="degraded")
    store.save_installation(native_installation, expected_revision=0)
    store.save_installation(installation(legacy, status="updating"), expected_revision=0)
    store.save_installation(installation(removed, status="removed"), expected_revision=0)
    store.save_runtime_selection(selection(beta, room="b"), expected_revision=0)
    assert navigation.rebuild(store)["status"] == "ready"

    unpublished = application("unpublished")
    navigation.begin_definition(unpublished.application_id, unpublished)
    with monkeypatch.context() as no_native_models:
        def unexpected(*_args, **_kwargs):
            pytest.fail("Serving Home must read prepared display declarations")

        no_native_models.setattr(ApplicationStore, "get_application", unexpected)
        no_native_models.setattr(ApplicationStore, "get_verified_release_projection", unexpected)
        response = client.get(path, headers=owner)
        assert response.status_code == 200
        assert response.json()["items"] == [
            {"application_id": "core:desktop", "scenario_id": "web_desktop", "title": "Desktop"},
            {"application_id": "current", "scenario_id": "stable_home", "title": "Current"},
            {"application_id": "legacy", "scenario_id": "legacy_home", "title": "Legacy"},
        ]

    retirement = replace(native_installation, status="removed", revision=2)
    navigation.begin_installation(retirement)
    pending = client.get(path, headers=owner)
    assert pending.status_code == 409
    assert pending.json()["detail"]["reason_code"] == "home_application_catalog_pending"
    store.save_installation(retirement, expected_revision=1)
    assert [item["application_id"] for item in client.get(path, headers=owner).json()["items"]] == [
        "core:desktop", "legacy",
    ]


def test_creation_cannot_reuse_a_deleted_identity(desktop_api):
    client,_,owner,_=desktop_api
    index.delete_workspace('b')
    response=client.post('/api/node/yjs/webspaces',headers=owner,json={'id':'b','title':'Replacement'})
    assert response.status_code==409
    assert response.json()['detail']=='desktop_identity_retired'
    assert index.get_workspace('b') is None


def test_home_change_does_not_navigate_the_shared_document(desktop_api,monkeypatch):
    client,_,owner,_=desktop_api
    from adaos.services.scenario import webspace_runtime
    index.set_workspace_current_scenario_overlay('b','current-application')
    choice={'application_id':'home-app','title':'Home','scenario_id':'home-entry'}
    installation = SimpleNamespace(application_id='home-app', status='active')

    def get_installation(application_id):
        if application_id != installation.application_id:
            raise FileNotFoundError(application_id)
        return installation

    monkeypatch.setattr(desktop_applications, '_home_application_store', lambda: SimpleNamespace(get_installation=get_installation))
    monkeypatch.setattr(desktop_applications, '_home_application_entry', lambda *_: choice)
    monkeypatch.setattr(webspace_runtime,'_scenario_exists_for_source_mode',lambda value,**_:bool(value) if value else None)
    async def unexpected(*_,**__): raise AssertionError('Home metadata must not navigate participants')
    monkeypatch.setattr(webspace_runtime,'switch_webspace_scenario',unexpected)
    response=client.patch('/api/node/yjs/webspaces/b',headers=owner,json={'home_application_id':'home-app','title':'Renamed'})
    assert response.status_code==200
    row=index.get_workspace('b')
    assert row.title=='Renamed' and row.effective_home_scenario=='home-entry'
    assert row.current_scenario_overlay=='current-application'
    assert row.home_scenario_ref_overlay['application_id']=='home-app'
    assert client.patch('/api/node/yjs/webspaces/b',headers=owner,json={'home_application_id':'unknown'}).status_code==422


def _visitor_grant(client, owner):
    return next(item for item in client.get('/api/node/yjs/webspaces/b/access', headers=owner).json()['grants']
                if item['subject']['id'] == 'visitor')


def test_participant_presentation_is_readonly_until_explicitly_delegated(desktop_api):
    client, _, owner, guest = desktop_api
    for path, body in [('desktop/pinned-applications', {'pinnedApplications': []}),
                       ('desktop/pinned-widgets', {'pinnedWidgets': []})]:
        assert client.post('/api/node/yjs/webspaces/b/' + path, headers=guest, json=body).status_code == 403
    assert client.patch('/api/node/yjs/webspaces/b/desktop', headers=guest, json={'iconOrder': []}).status_code == 403
    grant = _visitor_grant(client, owner)
    result = client.post('/api/node/yjs/webspaces/b/access/permissions', headers=owner,
                         json={'grant_id': grant['grant_id'], 'permissions': ['desktop.rename']})
    assert result.status_code == 200
    assert client.patch('/api/node/yjs/webspaces/b', headers=guest, json={'title': 'My desk'}).status_code == 200
    assert index.get_workspace('b').title == 'My desk'
    assert client.patch('/api/node/yjs/webspaces/b', headers=guest,
                        json={'title': 'Escalated', 'home_scenario': 'other'}).status_code == 403
    assert index.get_workspace('b').title == 'My desk'
    assert client.patch('/api/node/yjs/webspaces/a', headers=guest, json={'title': 'Private'}).status_code == 403


def test_layout_grant_does_not_authorize_structural_changes_or_escalation(desktop_api, monkeypatch):
    client, policy, owner, guest = desktop_api
    grant = _visitor_grant(client, owner)
    path = '/api/node/yjs/webspaces/b/access/permissions'
    assert client.post(path, headers=guest, json={'grant_id': grant['grant_id'], 'permissions': ['desktop.rename']}).status_code == 403
    assert client.post(path, headers=owner, json={'grant_id': grant['grant_id'], 'permissions': ['subnet.admin']}).status_code == 422
    assert client.post(path, headers=owner, json={'grant_id': grant['grant_id'], 'permissions': ['desktop.layout.reorder']}).status_code == 200
    writes = []
    monkeypatch.setattr(node_api, 'WebDesktopService', lambda: SimpleNamespace(
        set_icon_order_with_live_room=lambda values, target: writes.append((target, values)),
        get_snapshot_async=lambda _: _snapshot()))
    async def _snapshot():
        return SimpleNamespace(to_dict=lambda: {})
    assert client.patch('/api/node/yjs/webspaces/b/desktop', headers=guest, json={'iconOrder': ['one']}).status_code == 200
    assert writes == [('b', ['one'])]
    assert client.patch('/api/node/yjs/webspaces/b/desktop', headers=guest,
                        json={'iconOrder': ['bad'], 'pageSchema': {'widgets': []}}).status_code == 403
    assert writes == [('b', ['one'])]
    policy.set_permissions(DesktopPrincipal(policy.access.owner), 'b', grant['grant_id'], [])
    assert client.patch('/api/node/yjs/webspaces/b/desktop', headers=guest, json={'iconOrder': []}).status_code == 403


def test_endpoint_rename_is_delegated_only_for_the_verified_own_device(desktop_api, monkeypatch):
    from adaos.domain.personalization_access import DeviceKey
    from adaos.services import device_access
    client, policy, owner, guest = desktop_api
    policy.access.store.put_device_key(DeviceKey(user_id='visitor', device_id='browser-own', key_id='key', public_key_ref='public'))
    policy.access.store.update_session('visitor-session', {'device_id': 'browser-own'})
    grant = _visitor_grant(client, owner)
    policy.set_permissions(DesktopPrincipal(policy.access.owner), 'b', grant['grant_id'], ['endpoint.rename'])
    renamed = []
    monkeypatch.setattr(device_access, 'rename_device', lambda ref, name: renamed.append((ref, name)) or {'ok': True})
    base = '/api/node/yjs/webspaces/b/endpoints/'
    assert client.post(base + 'browser-other/name', headers=guest, json={'name': 'Other'}).status_code == 403
    assert client.post(base + 'browser-own/name', headers=guest, json={'name': 'My browser'}).status_code == 200
    assert renamed == [('browser:browser-own', 'My browser')]
    assert not policy.allowed(DesktopPrincipal(SubjectRef('user', 'visitor')), 'b', administer=True)


def test_application_checklist_uses_the_authenticated_participant_and_pin_permission(desktop_api, monkeypatch):
    client, policy, owner, guest = desktop_api
    reads, writes = [], []
    def choices(target, actor):
        reads.append((target, actor.actor.ref()))
        return [{'application_id': 'available', 'title': 'Available', 'pinned': False}]
    def save(target, selected, actor):
        writes.append((target, selected, actor.actor.ref()))
        return []
    monkeypatch.setattr(desktop_applications, 'desktop_application_choices', choices)
    monkeypatch.setattr(desktop_applications, 'set_desktop_application_pins', save)
    path = '/api/node/yjs/webspaces/b/desktop/pinned-applications'
    response = client.get(path, headers=guest)
    assert response.status_code == 200 and response.json()['can_edit'] is False
    assert reads == [('b', 'session:visitor-session')]
    assert client.post(path, headers=guest, json={'application_ids': ['available']}).status_code == 403
    grant = _visitor_grant(client, owner)
    policy.set_permissions(DesktopPrincipal(policy.access.owner), 'b', grant['grant_id'], ['desktop.applications.pin'])
    assert client.get(path, headers=guest).json()['can_edit'] is True
    assert client.post(path, headers=guest, json={'application_ids': ['available']}).status_code == 200
    assert writes == [('b', ['available'], 'session:visitor-session')]


@pytest.mark.parametrize(("diagnostic", "reason"), [
    ("private owner diagnostic", "desktop_pin_native_fact_unavailable"),
    ("desktop_pin_basis_preparing", "desktop_pin_basis_preparing"),
])
def test_unavailable_current_pin_choice_is_a_definitive_pre_effect_conflict(desktop_api, monkeypatch, diagnostic, reason):
    client, _, owner, _ = desktop_api
    def unavailable(*_args, **_kwargs):
        raise desktop_applications.DesktopPinChoicesUnavailable(diagnostic)
    monkeypatch.setattr(desktop_applications, '_observe_desktop_application_choices', unavailable)
    path = '/api/node/yjs/webspaces/b/desktop/pinned-applications'
    observed = client.get(path, headers=owner)
    assert observed.status_code == 409
    detail = {'error': 'desktop_pin_choices_unavailable', 'reason_code': reason, 'retryable': True}
    assert observed.json()['detail'] == detail
    command = client.post(path, headers=owner, json={'application_ids': ['available']})
    assert command.status_code == 409
    assert command.json()['detail'] == {**detail, 'accepted': False}
