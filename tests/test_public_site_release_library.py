from __future__ import annotations
import json
from pathlib import Path
import pytest
from adaos.services.public_site_root import PublicSiteRootService,PublicationRootError
from adaos.services.public_site_root_client import RootPublicationDelivery
from adaos.services.public_site_delivery import build_delivery_bundle
from adaos.services.site_studio.compiler import compile_site_revision
from adaos.services.site_studio.contracts import digest
from test_public_site_delivery import _source

POLICY={'publication':True,'custom_domains':True,'published_sites_limit':1,'custom_domains_limit':2}


class DomainProvider:
    def __init__(self):self.domains={};self.shared={'version':'original'};self.commits=0
    def prepare_domain_release(self,*,site_dir,workspace,platform_path,hostname,release):
        bundle=build_delivery_bundle(site_dir)
        plan={'site_id':bundle.site_id,'hostname':hostname,'deployment_digest':bundle.deployment_digest,
              'expected':self.domains.get(hostname),'release_id':release['release_id']}
        workspace.mkdir(parents=True,exist_ok=True)
        (workspace/'plan.json').write_text(json.dumps(plan),'utf8')
        return {'plan_digest':digest(plan),'deployment_digest':bundle.deployment_digest,'plan':plan}
    def publish_domain_release(self,*,site_dir,workspace,hostname,plan_digest):
        plan=json.loads((workspace/'plan.json').read_text('utf8'))
        assert digest(plan)==plan_digest
        assert build_delivery_bundle(site_dir).deployment_digest==plan['deployment_digest']
        assert self.domains.get(hostname)==plan['expected']
        self.domains[hostname]=plan['release_id'];self.commits+=1
        return {'deployment_digest':plan['deployment_digest'],'url':'https://'+hostname+'/'}


class Http:
    base_url='https://release-test.invalid'
    def __init__(self,root,subnet='owner'):self.root=root;self.subnet=subnet
    def request(self,method,path,*,json,timeout):
        action,args=json['action'],json['arguments']
        if action in ['begin','chunk']:
            call=getattr(self.root,action)
            value=call(self.subnet,args,POLICY) if action=='begin' else call(self.subnet,args)
        else:
            methods={'release_seal':'seal','release_list':'list','release_publish_prepare':'prepare',
                     'release_publish_commit':'commit','release_publish_status':'status'}
            call=getattr(self.root.release_library(),methods[action])
            value=call(self.subnet,args) if action in ['release_list','release_publish_status'] else call(self.subnet,args,POLICY)
        return {'ok':True,'result':value}


def compiled(directory, title):
    source=_source();source['id']='project';source['resources'][0]['data']['title']=title
    output=directory/title
    for name,value in compile_site_revision(source)['artifacts'].items():
        path=output/name;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(value if isinstance(value,str) else json.dumps(value,ensure_ascii=False),'utf8')
    return output


def retain(client,tmp_path,title):
    directory=compiled(tmp_path,title)
    projection=json.loads((directory/'site.projection.json').read_text('utf8'))
    client.bind_authoring({'site_id':'project','project_id':'project','revision_id':'draft-'+title,'source_digest':projection['source_digest']})
    return client.retain_release(site_dir=directory,workspace=tmp_path/('upload-'+title),platform_path='st_project00')['release']


def activate(client,release,host,operation,previous=None):
    plan=client.prepare_domain_publication(operation_id=operation,site_id='project',release_id=release['release_id'],hostname=host,expected_assignment_digest=previous)
    return client.publish_domain_publication(operation_id=operation,plan_digest=plan['plan_digest'],confirmed=True)


def setup(tmp_path):
    provider=DomainProvider();root=PublicSiteRootService(tmp_path/'root',provider);client=RootPublicationDelivery(Http(root))
    first=retain(client,tmp_path,'first')
    with root._db() as db:
        for host in ['beta.example.org','example.org']:
            db.execute('INSERT INTO domains VALUES(?,?,?,?,?)',(host,'owner','project','active','{}'))
    return root,client,provider,first


def test_old_prepared_release_survives_new_drafts_and_two_domains_are_independent(tmp_path):
    root,client,provider,first=setup(tmp_path)
    second=retain(client,tmp_path,'second')
    assert first['version']==1 and second['version']==2
    assert first['prepared_at'] and first['prepared_at']!=second['prepared_at']
    # Current authoring is second, but a retained first version stays publishable.
    production=activate(client,first,'example.org','publish-main')
    beta=activate(client,second,'beta.example.org','publish-beta')
    assert provider.domains=={'example.org':first['release_id'],'beta.example.org':second['release_id']}
    assert provider.shared=={'version':'original'}
    back=activate(client,first,'beta.example.org','rollback-beta',beta['assignment']['assignment_digest'])
    assert provider.domains['example.org']==production['release']['release_id']
    assert back['assignment']['previous_release_id']==second['release_id']
    restarted=RootPublicationDelivery(Http(PublicSiteRootService(tmp_path/'root',provider)))
    listed=restarted.list_releases('project')
    assert [r['version'] for r in listed['items']]==[2,1]
    assert {r['hostname']:r['version'] for r in listed['domains']}=={'beta.example.org':1,'example.org':1}
    assert provider.commits==3


def test_confirmed_publication_is_idempotent_and_stale_assignment_is_rejected(tmp_path):
    root,client,provider,first=setup(tmp_path)
    plan=client.prepare_domain_publication(operation_id='one',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    with pytest.raises(PublicationRootError,match='explicit confirmation'):
        client.publish_domain_publication(operation_id='one',plan_digest=plan['plan_digest'],confirmed=False)
    receipt=client.publish_domain_publication(operation_id='one',plan_digest=plan['plan_digest'],confirmed=True)
    assert client.publish_domain_publication(operation_id='one',plan_digest=plan['plan_digest'],confirmed=True)==receipt
    assert provider.commits==1
    provider.domain_reader_ready=lambda:False
    assert client.prepare_domain_publication(operation_id='one',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)['status']=='published'
    assert client.publish_domain_publication(operation_id='one',plan_digest=plan['plan_digest'],confirmed=True)==receipt
    with pytest.raises(PublicationRootError,match='Domain version changed'):
        client.prepare_domain_publication(operation_id='stale',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    assert provider.commits==1


def test_release_library_has_owner_scope_and_requires_verified_site_domain(tmp_path):
    root,client,provider,first=setup(tmp_path)
    foreign=RootPublicationDelivery(Http(root,'another-owner'))
    with pytest.raises(PublicationRootError):foreign.list_releases('project')
    with pytest.raises(PublicationRootError,match='active verified domain'):
        client.prepare_domain_publication(operation_id='bad-host',site_id='project',release_id=first['release_id'],hostname='other.example.org',expected_assignment_digest=None)
    assert not provider.domains


def test_release_sealing_never_activates_and_keeps_version_on_identical_retry(tmp_path):
    root,client,provider,first=setup(tmp_path)
    identity=json.loads((tmp_path/'upload-first/root-operation.json').read_text('utf8'))
    again=root.release_library().seal('owner',{'operation_id':identity['operation_id']},POLICY)['release']
    assert again==first and client.list_releases('project')['total']==1
    assert not provider.domains and provider.commits==0 and provider.shared=={'version':'original'}


def test_uncertain_publication_blocks_following_operations_and_keeps_release_ready(tmp_path):
    root,client,provider,first=setup(tmp_path)
    def uncertain(**kwargs):raise TimeoutError('Lost provider acknowledgement')
    provider.publish_domain_release=uncertain
    plan=client.prepare_domain_publication(operation_id='uncertain',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    with pytest.raises(TimeoutError):client.publish_domain_publication(operation_id='uncertain',plan_digest=plan['plan_digest'],confirmed=True)
    assert client.domain_publication_status('uncertain')['status']=='reconciliation_required'
    with pytest.raises(PublicationRootError,match='needs reconciliation'):
        client.prepare_domain_publication(operation_id='unsafe-repeat',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    listed=client.list_releases('project')
    assert listed['items'][0]['status']=='ready'
    assert next(d for d in listed['domains'] if d['hostname']=='example.org')['publication_pending'] is True
    assert listed['can_publish'] is False
    with pytest.raises(PublicationRootError,match='Hosting publication needs reconciliation'):
        client.prepare_domain_publication(operation_id='other-host',site_id='project',release_id=first['release_id'],hostname='beta.example.org',expected_assignment_digest=None)


def test_host_assignments_count_one_site_and_library_is_paginated(tmp_path):
    root,client,provider,first=setup(tmp_path);second=retain(client,tmp_path,'second')
    activate(client,first,'example.org','one');activate(client,second,'beta.example.org','two')
    assert root.usage('owner',POLICY)['published']==1
    page=client.list_releases('project',limit=1)
    assert page['items'][0]['version']==2 and page['next_offset']==1
    assert client.list_releases('project',limit=1,offset=1)['items'][0]['version']==1


def test_old_delivery_reader_blocks_activation_without_losing_prepared_versions(tmp_path):
    root,client,provider,first=setup(tmp_path)
    provider.domain_reader_ready=lambda:False
    assert client.list_releases('project')['can_publish'] is False
    with pytest.raises(PublicationRootError,match='reader update'):
        client.prepare_domain_publication(operation_id='old-reader',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    assert client.list_releases('project')['items'][0]['release_id']==first['release_id']
    assert not provider.domains


def test_read_only_refresh_finishes_an_abandoned_publishing_intent_without_republishing(tmp_path,monkeypatch):
    from adaos.services.public_site_releases import PublicSiteReleaseLibrary
    root,client,provider,first=setup(tmp_path)
    plan=client.prepare_domain_publication(operation_id='crashed',site_id='project',release_id=first['release_id'],hostname='example.org',expected_assignment_digest=None)
    def crashed(*args,**kwargs):raise SystemExit('Root stopped after provider acknowledgement')
    with monkeypatch.context() as patch:
        patch.setattr(PublicSiteReleaseLibrary,'_finish',crashed)
        with pytest.raises(SystemExit):client.publish_domain_publication(operation_id='crashed',plan_digest=plan['plan_digest'],confirmed=True)
    assert provider.commits==1
    provider.observe_domain_release=lambda **args:{'ok':True,'deployment_digest':first['deployment_digest']}
    fresh=RootPublicationDelivery(Http(PublicSiteRootService(tmp_path/'root',provider)))
    listed=fresh.list_releases('project')
    assert fresh.domain_publication_status('crashed')['status']=='published'
    assert next(d for d in listed['domains'] if d['hostname']=='example.org')['release_id']==first['release_id']
    assert listed['can_publish'] is True and provider.commits==1
