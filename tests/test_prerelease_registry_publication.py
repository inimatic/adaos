from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_application_service import _application, _release
from adaos.services.root.service import RootDeveloperService, RootServiceError
from test_application_lifecycle_operations import operations
from test_native_trial_runtime import activation_record, native_paths


@pytest.mark.parametrize("shared_stable", ["base", "candidate", "genesis_candidate", "unrelated"])
def test_catalog_checkout_checks_original_base_when_candidate_is_already_project_stable(tmp_path, monkeypatch, shared_stable):
    from test_application_distribution import _accepted_candidate, _service
    from adaos.services.artifact_pipeline.candidates import CandidateError
    from adaos.services.artifact_pipeline import registry_checkout

    _, candidates, releases, packages, remote, admission = _service(tmp_path)

    def make(version, base=None):
        return _accepted_candidate(tmp_path, version=version, base=base, candidates=candidates,
                                   releases=releases, packages=packages, admission=admission)

    original, base = make("1.0.0")
    candidate, plan = (original, base) if shared_stable == "genesis_candidate" else make("1.1.0", base)
    _, unrelated = make("1.2.0", base)
    remote.repository.put_release(base)
    current = {"base": base, "candidate": plan, "genesis_candidate": plan, "unrelated": unrelated}[shared_stable]
    publication = SimpleNamespace(candidate_store=candidates, state_root=tmp_path, workspace_root=tmp_path,
                                  get_candidate_release=lambda _: plan, current_stable=lambda _: current, remote=remote)
    git = SimpleNamespace(
        remote_url=lambda *_: "test-registry",
        ensure_repo=lambda target, *_args, **_kwargs: Path(target).mkdir(parents=True),
        sparse_add=lambda *_: None,
    )
    monkeypatch.setattr(registry_checkout.shutil, "disk_usage", lambda _: SimpleNamespace(free=12 * 1024**3))
    checkout = registry_checkout.registry_metadata_checkout(
        SimpleNamespace(git=git), publication, candidate.candidate_id, remote="origin", branch="main"
    )
    if shared_stable == "unrelated":
        with pytest.raises(CandidateError, match="base_release_moved"), checkout:
            pytest.fail("A different Stable release cannot be used as the Candidate base")
    else:
        with checkout as target:
            assert target.is_dir()


@pytest.mark.parametrize('admitted', [True, False])
@pytest.mark.parametrize('bundle_available', [True, False])
def test_beta_publishes_only_catalog_metadata_after_exact_source_and_cbs_checks(tmp_path, monkeypatch, admitted, bundle_available):
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
    from adaos.services.artifact_pipeline import registry_checkout
    from adaos.services.capability_binding_state import default_distribution
    release = _release(version='1.1.0')
    plan = SimpleNamespace(release=release.project_release)
    calls=[]
    class Git:
        def current_commit(self,*args):return 'a'*40
        def changed_files(self,*args,**kwargs):return ['semantic/catalog/index.json']
        def commit_subpath(self,*args,**kwargs):calls.append(('commit',kwargs['subpath']))
        def publish_commit(self,*args,**kwargs):calls.append(('push',kwargs))
    repo=tmp_path/'metadata';repo.mkdir()
    (repo/'registry.json').write_text('{"version":2,"skills":[],"scenarios":[],"projects":[]}', encoding='utf-8')
    @contextmanager
    def checkout(*args,**kwargs):
        calls.append(('checkout',kwargs))
        yield repo
    monkeypatch.setattr(registry_checkout,'registry_metadata_checkout',checkout)
    monkeypatch.setattr(NativeTrialRuntime,'_resolve_immutable',lambda *args,**kwargs:SimpleNamespace(
        packages=('exact-package',),verified_source=lambda package:calls.append(('verified_source',package))))
    monkeypatch.setattr(NativeApplicationCBSAdmissionService,'find_by_project_release',lambda *args,**kwargs:
        {'status':'admitted','environment_profile':{}} if admitted else None)
    monkeypatch.setattr(default_distribution,'validate_default_distribution_query',lambda **kwargs:calls.append(('query',kwargs)))
    projection=SimpleNamespace(registry_root=None,
        prepare_release=lambda *args,**kwargs:{'paths':['semantic/applications']},
        prepare_public_application=lambda *args,**kwargs:calls.append(('catalog',kwargs)) or {'paths':['semantic/catalog']})
    root=RootDeveloperService.__new__(RootDeveloperService)
    root.ctx=SimpleNamespace(git=Git(),paths=SimpleNamespace(state_dir=lambda:tmp_path/'state'),
        config=SimpleNamespace(role='hub', subnet_id='sn_test'),
        settings=SimpleNamespace(git_author_name='Test',git_author_email='test@example.com'))
    root._load_config=lambda:None
    root._artifact_publication_service=lambda _:SimpleNamespace(get_candidate_release=lambda _:plan,
        candidate_store=SimpleNamespace(load=lambda _:SimpleNamespace(candidate_id=release.accepted_candidate_id,
            status='accepted', release_digest=release.release_digest)),
        package_store=object(),promote=lambda *args,**kwargs:pytest.fail('Beta promoted Workspace'))
    root._public_application_for_candidate=lambda *args,**kwargs:(_application(),release)
    root._semantic_registry_projection=lambda:projection
    def bundle(**kwargs):
        calls.append(('install_bundle', kwargs))
        if not bundle_available:
            raise TimeoutError('install bundle unavailable')
        return {'bundle_digest':'sha256:'+'b'*64}
    root._publish_default_resolved_distribution = bundle
    from test_workspace_catalog_validation import proof_for
    def export(*args):
        calls.append(('tests',release.accepted_candidate_id))
        return proof_for(project=release.project_release.project_id,version=release.project_release.version,
            digest=release.release_digest,package=release.project_release.components[0].digest,
            revision=release.project_release.source_ref.revision)
    monkeypatch.setattr('adaos.services.applications.test_acceptance.export_candidate_test_proof',export)
    import subprocess
    subprocess.run(['git','init',str(repo)],check=True,capture_output=True)
    subprocess.run(['git','-C',str(repo),'add','registry.json'],check=True)
    subprocess.run(['git','-C',str(repo),'-c','user.name=Test','-c','user.email=test@example.com',
        'commit','-m','Metadata baseline'],check=True,capture_output=True)
    if not admitted:
        with pytest.raises(RootServiceError,match='EnvironmentProfile'):
            root.publish_project_candidate_source(release.accepted_candidate_id,channel='prerelease')
        assert [name for name,_ in calls]==['verified_source']
        return
    if not bundle_available:
        with pytest.raises(TimeoutError, match='install bundle'):
            root.publish_project_candidate_source(release.accepted_candidate_id, channel='prerelease')
        assert not any(name == 'push' and value['ref'] == 'refs/heads/main' for name, value in calls)
        return
    result=root.publish_project_candidate_source(release.accepted_candidate_id,channel='prerelease')
    assert result['release_digest']==release.release_digest
    assert result['publication']['branch']=='main'
    assert ('catalog',{'channel':'prerelease'}) in calls
    assert [name for name,_ in calls].index('query') < [name for name,_ in calls].index('push')
    assert [name for name,_ in calls].index('tests') < [name for name,_ in calls].index('checkout')
    main_push = next(i for i, (name, value) in enumerate(calls) if name == 'push' and value['ref'] == 'refs/heads/main')
    retained = next(i for i, (name, value) in enumerate(calls) if name == 'push' and value['ref'].startswith('refs/tags/catalog-snapshots/'))
    assert retained < [name for name,_ in calls].index('install_bundle') < main_push
    committed = next(value for name,value in calls if name=='commit')
    assert committed[0].startswith('semantic/test-acceptance/')
    assert committed[1:] == ('semantic/applications','semantic/catalog')
    assert (repo/'registry.json').read_text(encoding='utf-8') == '{"version":2,"skills":[],"scenarios":[],"projects":[]}'


def test_recovery_cannot_finish_after_only_reconciling_the_root_pointer(operations, monkeypatch):
    from adaos.sdk.builder import applications
    ops, subnet, _, candidate = operations
    calls=[]
    app=ops.store.get_application('example')
    monkeypatch.setattr(applications,'_application_service',lambda:ops.service)
    monkeypatch.setattr(applications,'_application',lambda *_:app)
    monkeypatch.setattr(applications,'_state_dir',lambda:ops.state)
    distribution=SimpleNamespace(reconcile=lambda _:calls.append('reconcile'),
        publish_trial=lambda *args,**kwargs:calls.append('pointer') or {'release':{'release_digest':candidate.release_digest}})
    monkeypatch.setattr(applications,'_distribution_service',lambda:distribution)
    monkeypatch.setattr(applications,'get_stable_source_publisher',lambda:object())
    def unavailable(*args,**kwargs):
        calls.append('catalog')
        assert kwargs['channel']=='prerelease' and kwargs['require_application_catalog'] is True
        assert kwargs['release_notes']=='Retained Beta notes'
        raise TimeoutError('catalog not sealed yet')
    monkeypatch.setattr(applications,'StableSourceProjectionService',lambda *args,**kwargs:SimpleNamespace(publish=unavailable))
    operation={'action':'publish_prerelease','application_id':'example','actor_ref':'user:owner','subnet_ref':subnet,
        'expected_revision':app.revision,'idempotency_key':'retained-publication',
        'intent':{'candidate_id':candidate.candidate_id,'mode':'prerelease','release_notes':'Retained Beta notes'}}
    with pytest.raises(TimeoutError,match='not sealed'):
        applications._replay_development_operation(operation)
    assert calls==['reconcile','pointer','catalog']


def test_prerelease_assets_prepare_without_selecting_a_channel(tmp_path):
    from adaos.services.applications import ApplicationService, ApplicationStore, StableSourceProjectionService
    from adaos.services.applications.source_projection import StableSourceProjectionError
    from test_application_distribution import _sealed_catalog
    service = ApplicationService(ApplicationStore(tmp_path / 'applications'))
    app = service.register(_application())
    stable = service.register_release(_release(version='1.0.0'))
    service.move_channel(app.application_id, 'stable', stable.release_digest,
        publisher_ref=app.publisher_ref, expected_release_digest=None)
    release = service.register_release(_release(version='1.1.0'))
    calls = []
    def publish(**kwargs):
        calls.append(kwargs)
        assert kwargs['channel'] == 'prerelease'
        return {**_sealed_catalog(app.application_id, release.release_digest),
            'repository': 'inimatic/adaos-registry', 'commit': 'a' * 40,
            'source_revision': release.project_release.source_ref.revision}
    projection = StableSourceProjectionService(service, publisher=publish)
    prepared = projection.prepare_prerelease(app.application_id, release.release_digest,
        publisher_ref=app.publisher_ref, release_notes='Prepare exact Beta')
    assert len(calls) == 1
    assert not service.store.get_channels(app.application_id)['channels'].get('prerelease')
    with pytest.raises(StableSourceProjectionError, match='exact current prerelease'):
        projection.publish(app.application_id, release.release_digest, publisher_ref=app.publisher_ref,
            release_notes='Prepare exact Beta', channel='prerelease', require_application_catalog=True)
    service.move_channel(app.application_id, 'prerelease', release.release_digest,
        publisher_ref=app.publisher_ref, expected_release_digest=None)
    confirmed = projection.publish(app.application_id, release.release_digest, publisher_ref=app.publisher_ref,
        release_notes='Prepare exact Beta', channel='prerelease', require_application_catalog=True)
    assert confirmed == prepared and len(calls) == 1
