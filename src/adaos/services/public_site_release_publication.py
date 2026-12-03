"""Node control plane for the Root-owned prepared-release library."""
from __future__ import annotations
from pathlib import Path
import uuid
from adaos.services.artifact_pipeline.storage import atomic_write_json,mutation_lock
from adaos.services.public_site_delivery import build_delivery_bundle
from adaos.services.site_studio.publication_export import export_publication


class PreparedReleasePublication:
    def prepared_releases(self, *, scenario_id,skill_id,webspace_id,project_id,offset=0,limit=50):
        active,_,_=self._active_authoring(scenario_id=scenario_id,skill_id=skill_id,webspace_id=webspace_id,project_id=project_id)
        supported=getattr(self.delivery,'supports_release_library',lambda:False)
        try:
            if not supported():
                return {'available':False,'items':[],'domains':[],'total':0,'next_offset':None,
                        'reason_code':'release_library_root_update_required'}
            return {'available':True,**self.delivery.list_releases(active['site_id'],offset=offset,limit=limit)}
        except RuntimeError as error:
            return {'available':False,'items':[],'domains':[],'total':0,'next_offset':None,
                    'reason_code':getattr(error,'code',None) or getattr(error,'error_code',None) or 'release_library_unavailable'}

    def prepare_release(self, *, scenario_id,skill_id,webspace_id,project_id,expected_revision_id,expected_source_digest):
        active,database,files_root=self._active_authoring(scenario_id=scenario_id,skill_id=skill_id,webspace_id=webspace_id,project_id=project_id)
        self._assert_expected(active,expected_revision_id,expected_source_digest)
        if not getattr(self.delivery,'supports_release_library',lambda:False)():
            raise RuntimeError('Root update is required for independent domain releases')
        from adaos.services.public_site_publication import _canonical_public_url
        release_operation='psrel_'+uuid.uuid4().hex
        private=self.private_root/'prepared-releases'/release_operation
        with mutation_lock(self.lock_path,timeout_s=30):
            registry=self._registry_with_legacy_bootstrap(active['site_id'])
            platform_path=self._ensure_platform_path(registry,active['site_id'])
            receipt=export_publication(database,files_root,private/'site',
                canonical_base_url=_canonical_public_url(registry,active['site_id'],platform_path,'prod'))
            if receipt['revision_id']!=active['revision_id'] or receipt['source_digest']!=active['source_digest']:
                raise ValueError('Site revision changed while preparing the release')
            self.component_registry.admit_bundle(private/'site',actor='skill:'+skill_id,operation_id=release_operation)
        result=self.delivery.retain_release(site_dir=private/'site',workspace=private/'upload',platform_path=platform_path)
        bundle=build_delivery_bundle(private/'site');release=result['release']
        if (release['site_id']!=active['site_id'] or release['bundle_digest']!=bundle.manifest['bundle_digest']
                or release['source_digest']!=active['source_digest']):
            raise RuntimeError('Root retained release does not match the reviewed snapshot')
        atomic_write_json(private/'release.json',release)
        return {'release':release}

    def prepare_domain_publication(self, *, scenario_id,skill_id,webspace_id,project_id,
                                   release_id,hostname,operation_id,expected_assignment_digest=None):
        active,_,_=self._active_authoring(scenario_id=scenario_id,skill_id=skill_id,webspace_id=webspace_id,project_id=project_id)
        # Current project selection is checked, but current draft/source revision
        # deliberately does not invalidate a previously retained release.
        return self.delivery.prepare_domain_publication(site_id=active['site_id'],release_id=release_id,
            hostname=hostname,operation_id=operation_id,expected_assignment_digest=expected_assignment_digest)

    def publish_domain_release(self, *, scenario_id,skill_id,webspace_id,project_id,operation_id,plan_digest,confirmed):
        active,_,_=self._active_authoring(scenario_id=scenario_id,skill_id=skill_id,webspace_id=webspace_id,project_id=project_id)
        operation=self.delivery.domain_publication_status(operation_id)
        if operation['site_id']!=active['site_id']:raise PermissionError('Domain publication belongs to another selected project')
        if confirmed is not True:raise ValueError('Domain publication requires explicit confirmation')
        return self.delivery.publish_domain_publication(operation_id=operation_id,plan_digest=plan_digest,confirmed=True)
