"""The browser service gateway follows Core's Application channel authority."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from adaos.services.skill import service_supervisor as services
from adaos.services.applications import store as application_store
from adaos.services.applications import runtime_channel, trial_runtime


@pytest.fixture
def selected(monkeypatch,tmp_path):
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    selection=SimpleNamespace(application_id='owned-app',runtime_root_ref='trial:candidate',release_digest='digest',
                              source='local_trial',revision=1)
    owner=SimpleNamespace(paths=SimpleNamespace(state_dir=lambda:tmp_path))
    default=SimpleNamespace(_ctx=owner)
    channel=SimpleNamespace(read_snapshot=lambda:SimpleNamespace(selected_edition=selection,placements=()))
    @contextmanager
    def execution(root,digest,**kwargs):
        assert root==selection.runtime_root_ref and digest==selection.release_digest
        yield
    channel.execution=execution
    store=SimpleNamespace(selected_editions=lambda:(selection,),release_has_component=lambda *args,**kwargs:True,
        get_release=lambda *args:SimpleNamespace(project_release=SimpleNamespace(version='1.0.0')))
    monkeypatch.setattr(ApplicationNavigationProjection, 'component_candidates', lambda _nav, ref, **_kwargs:
        SimpleNamespace(selected_editions=store.selected_editions() if ref == 'skill:owned-service' else ()))
    monkeypatch.setattr(application_store,'ApplicationStore',lambda path:store)
    monkeypatch.setattr(runtime_channel,'ApplicationRuntimeChannel',lambda *args:channel)
    trial_ctx=SimpleNamespace(paths=SimpleNamespace(state_dir=lambda:tmp_path/'trial'))
    calls=[]
    runtime=SimpleNamespace(ready_manager=lambda name:calls.append(name),context=lambda:trial_ctx)
    def resolve(ctx, candidate, digest, *, application_id):
        assert application_id == selection.application_id
        return runtime
    monkeypatch.setattr(trial_runtime.NativeTrialRuntime,'resolve',resolve)
    monkeypatch.setattr(services,'ServiceSkillSupervisor',lambda:SimpleNamespace(_ctx=trial_ctx,_shutdown_requested=False))
    monkeypatch.setattr(services,'_APPLICATION_SUPERVISORS',{})
    return default,selection,store,channel,trial_ctx,calls


def test_selected_trial_service_has_its_own_verified_runtime_context(selected):
    default,selection,store,channel,trial_ctx,calls=selected
    first=services.selected_application_service_supervisor('owned-service',default)
    assert first is not default and first._ctx is trial_ctx
    assert first._application_services['owned-service']['ADAOS_APPLICATION_RELEASE_VERSION']=='1.0.0'
    assert services.selected_application_service_supervisor('owned-service',default) is first
    assert calls==['owned-service','owned-service']


def test_workspace_and_unowned_services_keep_default_supervisor(selected):
    default,selection,store,channel,*_=selected
    selection.runtime_root_ref='workspace'
    selection.source='stable_installation'
    assert services.selected_application_service_supervisor('owned-service',default) is default
    assert services.selected_application_service_supervisor('shared-service',default) is default


def test_pending_or_retired_runtime_never_falls_back_to_workspace(selected):
    default,selection,store,channel,*_=selected
    @contextmanager
    def unavailable(*args,**kwargs):
        raise runtime_channel.RuntimeChannelConflict('pending or retired')
        yield
    channel.execution=unavailable
    with pytest.raises(runtime_channel.RuntimeChannelConflict):
        services.selected_application_service_supervisor('owned-service',default)
    assert not services._APPLICATION_SUPERVISORS


def test_service_membership_is_checked_once_per_distinct_release_not_placement(selected):
    default, selection, store, channel, *_ = selected
    placements = [SimpleNamespace(**vars(selection), webspace_id=f'host-{index}') for index in range(80)]
    membership_calls = []
    channel_reads = []
    def membership(application_id, digest, **kwargs):
        membership_calls.append((application_id, digest))
        return application_id == 'owned-app'
    store.release_has_component = membership
    channel.read_snapshot = lambda: channel_reads.append(True) or SimpleNamespace(
        selected_edition=selection, placements=tuple(placements))
    assert services.selected_application_service_supervisor('owned-service', default) is not default
    assert membership_calls == [('owned-app', 'digest')]
    assert len(channel_reads) == 1
    # No cross-request authority cache: a later retirement is read again.
    channel.read_snapshot = lambda: SimpleNamespace(selected_edition=None, placements=())
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='removed'):
        services.selected_application_service_supervisor('owned-service', default)


@pytest.fixture
def prepared_services(tmp_path):
    from adaos.domain.artifact_release import ResolvedDependency
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from test_application_registry_navigation import application, digest, release, selection

    store = application_store.ApplicationStore(tmp_path)
    app = application('owned_app', 'main')
    selected_release = release(app, 'main', supporting=('skill:owned_service',))
    store.save_application(app, expected_revision=0)
    store.put_release(selected_release)
    for index in range(3):
        store.save_runtime_selection(selection(selected_release, room=f'host-{index}', trial=False), expected_revision=0)
    shared = ResolvedDependency(kind='skill', artifact_id='owned_service', version='1.0.0',
                                package_digest=digest('owned_service'), version_spec='^1.0.0')
    for index in range(12):
        unrelated = application(f'unrelated_{index}', f'screen_{index}')
        value = release(unrelated, f'screen_{index}', dependencies=(shared,) if index == 0 else ())
        store.save_application(unrelated, expected_revision=0)
        store.put_release(value)
        store.save_runtime_selection(selection(value, room=f'other-{index}', trial=False), expected_revision=0)
    nav = ApplicationRegistryProjection(tmp_path).navigation
    nav.rebuild(store)
    default = SimpleNamespace(_ctx=SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)))
    return SimpleNamespace(store=store, nav=nav, app=app, release=selected_release, default=default)


def test_prepared_service_resolution_checks_only_the_exact_selected_owner(prepared_services, monkeypatch):
    world = prepared_services
    membership = application_store.ApplicationStore.release_has_component
    calls = []

    def counted(store, app_id, digest, **kwargs):
        calls.append((app_id, digest))
        return membership(store, app_id, digest, **kwargs)

    monkeypatch.setattr(application_store.ApplicationStore, 'release_has_component', counted)
    monkeypatch.setattr(application_store.ApplicationStore, 'list_runtime_selections',
                        lambda *_: pytest.fail('prepared service route enumerated runtime channels'))
    monkeypatch.setattr(application_store.ApplicationStore, 'list_selected_runtime_editions',
                        lambda *_: pytest.fail('prepared service route enumerated editions'))
    assert services.selected_application_service_supervisor('owned_service', world.default) is world.default
    assert world.default._application_services['owned_service'] == {
        'ADAOS_APPLICATION_ID': world.app.application_id,
        'ADAOS_APPLICATION_RELEASE_DIGEST': world.release.release_digest,
        'ADAOS_APPLICATION_RELEASE_VERSION': world.release.project_release.version,
        'ADAOS_APPLICATION_RUNTIME_ROOT': 'workspace',
    }
    assert calls == [(world.app.application_id, world.release.release_digest)]
    calls.clear()
    assert services.selected_application_service_supervisor('missing_service', world.default) is world.default
    assert calls == []


def test_unprepared_service_does_not_scan_selected_editions(prepared_services, monkeypatch):
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    monkeypatch.setattr(ApplicationNavigationProjection, 'component_candidates', lambda *_, **__: None)
    monkeypatch.setattr(application_store.ApplicationStore, 'list_selected_runtime_editions',
                        lambda *_: pytest.fail('unprepared service route enumerated editions'))
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='projection unavailable'):
        services.selected_application_service_supervisor('owned_service', prepared_services.default)


def test_prepared_service_does_not_fall_back_when_its_owner_projection_is_pending(prepared_services, monkeypatch):
    world = prepared_services
    snapshot = world.store.read_application_runtime_channel(world.app.application_id)
    descriptor = world.nav.release_interface(world.app.application_id, world.release.release_digest)
    world.nav.begin_selection(snapshot, descriptor)
    monkeypatch.setattr(application_store.ApplicationStore, 'list_runtime_selections',
                        lambda *_: pytest.fail('pending service route enumerated runtime channels'))
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='projection unavailable'):
        services.selected_application_service_supervisor('owned_service', world.default)


def test_prepared_service_resolves_independent_edition_without_any_placement(prepared_services, monkeypatch):
    world = prepared_services
    channel = runtime_channel.ApplicationRuntimeChannel(world.store.state_dir, world.app.application_id)
    current = channel.read_snapshot()
    while current.placements:
        assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
        current = channel.read_snapshot()
    monkeypatch.setattr(application_store.ApplicationStore, 'list_selected_runtime_editions',
                        lambda *_: pytest.fail('prepared service route enumerated editions'))
    monkeypatch.setattr(application_store.ApplicationStore, 'get_runtime_selection',
                        lambda *_: pytest.fail('logical service must not need a placement'))
    assert services.selected_application_service_supervisor('owned_service', world.default) is world.default
    projection = world.default._application_services['owned_service']
    assert projection['ADAOS_APPLICATION_ID'] == world.app.application_id
    assert projection['ADAOS_APPLICATION_RELEASE_DIGEST'] == current.selected_edition.release_digest
    assert channel.read() == ()


def test_prepared_service_detects_a_second_owner_during_lease_admission(prepared_services, monkeypatch):
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from test_application_registry_navigation import application, release, selection

    world = prepared_services
    other = application('second_owner', 'secondary')
    value = release(other, 'secondary', supporting=('skill:owned_service',))
    world.store.save_application(other, expected_revision=0)
    world.store.put_release(value)
    original = ApplicationNavigationProjection.component_candidates
    cuts = []

    def observed(nav, *args, **kwargs):
        cuts.append(True)
        if len(cuts) == 2:
            world.store.save_runtime_selection(selection(value, room='other-desktop', trial=False), expected_revision=0)
        return original(nav, *args, **kwargs)

    monkeypatch.setattr(ApplicationNavigationProjection, 'component_candidates', observed)
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='authority changed'):
        services.selected_application_service_supervisor('owned_service', world.default)
    assert len(cuts) == 2
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='conflicting'):
        services.selected_application_service_supervisor('owned_service', world.default)


def test_distinct_legacy_runtime_roots_are_not_hidden_by_membership_deduplication(selected):
    default, selection, store, channel, *_ = selected
    other = SimpleNamespace(application_id=selection.application_id,
        runtime_root_ref='trial:other', release_digest=selection.release_digest)
    store.selected_editions = lambda: (selection, other)
    channel.read_snapshot = lambda: None
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='conflicting'):
        services.selected_application_service_supervisor('owned-service', default)


def test_different_application_service_owners_remain_ambiguous(selected):
    default, selection, store, channel, *_ = selected
    other = SimpleNamespace(application_id='another-owner', runtime_root_ref='workspace', release_digest='other')
    store.selected_editions = lambda: (selection, other)
    channel.read_snapshot = lambda: None
    with pytest.raises(runtime_channel.RuntimeChannelConflict, match='conflicting'):
        services.selected_application_service_supervisor('owned-service', default)


def test_retirement_stops_only_obsolete_supervisors_of_this_application(selected):
    import asyncio
    default,selection,store,channel,*_=selected
    previous=services.selected_application_service_supervisor('owned-service',default)
    stopped=[]
    async def stop_previous(): stopped.append('owned')
    async def stop_other(): stopped.append('other')
    previous.shutdown=stop_previous
    state=str(default._ctx.paths.state_dir().resolve())
    other=SimpleNamespace(shutdown=stop_other)
    services._APPLICATION_SUPERVISORS[(state,'other-app','trial:other','other-digest')]=other
    selection.runtime_root_ref='workspace'
    selection.source='stable_installation'
    active=services.selected_application_service_supervisor('owned-service',default)
    asyncio.run(services.retire_application_service_supervisors('owned-service',active,default))
    assert stopped==['owned']
    assert list(services._APPLICATION_SUPERVISORS.values())==[other]


def test_trial_selection_retires_workspace_process_and_watchdog_before_start(selected):
    import asyncio
    default,*_=selected
    default._activated_services={'owned-service','other-service'}
    stopped=[]
    async def stop(name):
        default._activated_services.discard(name)
        stopped.append(name)
    default.stop=stop
    active=asyncio.run(services.resolve_service_supervisor('owned-service',default))
    assert active is not default
    assert stopped==['owned-service']
    assert default._activated_services=={'other-service'}
    asyncio.run(services.resolve_service_supervisor('owned-service',default))
    assert stopped==['owned-service']


def test_same_core_listener_from_another_application_namespace_cannot_be_adopted():
    supervisor=services.ServiceSkillSupervisor.__new__(services.ServiceSkillSupervisor)
    expected={'ADAOS_APPLICATION_ID':'owned-app','ADAOS_APPLICATION_RELEASE_DIGEST':'new-release','ADAOS_APPLICATION_RUNTIME_ROOT':'trial:new'}
    supervisor._application_services={'owned-service':expected}
    listener={'ownership_verified':True,'workdir_matches':True,'owner_application':{**expected,'ADAOS_APPLICATION_RUNTIME_ROOT':'workspace'}}
    assert not supervisor._listener_matches_application('owned-service',listener)
    listener['owner_application']=expected
    assert supervisor._listener_matches_application('owned-service',listener)
    listener['workdir_matches']=False
    assert not supervisor._listener_matches_application('owned-service',listener)


def test_named_api_controls_use_selected_supervisor_and_fail_closed(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from adaos.apps.api import server
    default=SimpleNamespace()
    calls=[]
    async def refresh(**kwargs): pass
    async def start(name): calls.append(('start',name))
    async def restart(name): calls.append(('restart',name))
    active=SimpleNamespace(refresh_discovered=refresh,start=start,restart=restart)
    async def resolve(name,provided):
        assert name=='owned-service' and provided is default
        return active
    monkeypatch.setattr(server,'get_service_supervisor',lambda:default)
    monkeypatch.setattr(services,'resolve_service_supervisor',resolve)
    asyncio.run(server.start_service('owned-service'))
    asyncio.run(server.restart_service('owned-service'))
    assert calls==[('start','owned-service'),('restart','owned-service')]
    async def unavailable(*args):raise runtime_channel.RuntimeChannelConflict('transitioning')
    monkeypatch.setattr(services,'resolve_service_supervisor',unavailable)
    with pytest.raises(HTTPException) as failure:asyncio.run(server.start_service('owned-service'))
    assert failure.value.status_code==503
    assert len(calls)==2
