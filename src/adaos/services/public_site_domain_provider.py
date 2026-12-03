"""Infrastructure-only coordination of a release assignment to one hostname."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
import urllib.request

from adaos.services.artifact_pipeline.storage import atomic_write_json,mutation_lock
from adaos.services.site_studio.contracts import digest


def read(path):
    return json.loads(Path(path).read_text('utf8'))


def inventory(directory):
    return {p.relative_to(directory).as_posix():'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.rglob('*')) if p.is_file() and not p.is_symlink()} if directory.is_dir() else {}


class DomainPreparationChanged(ValueError):
    publication_effects_started = False


class DomainReleaseDelivery:
    def domain_reader_ready(self):
        try:
            request=urllib.request.Request('https://cf.p.adaos.io/healthz',headers={'Accept':'application/json'})
            with urllib.request.urlopen(request,timeout=5) as response:
                return json.load(response).get('features',{}).get('domain_release_binding_v2') is True
        except (OSError,ValueError):
            return False

    def _domain_release_cli(self, command, *, site_dir, workspace, hostname, platform_path, release_id, plan_digest=None):
        script=self.script.with_name('public-site-domain-release.py')
        for path in [script,self.secrets,self.client_release]:
            if not path.is_file():raise RuntimeError('Domain release publication support is unavailable')
        args=[sys.executable,str(script),'--secrets-file',str(self.secrets),'--workspace',str(workspace.resolve()),
              '--adaos-root',str(self.adaos_root),'--site-dir',str(site_dir.resolve()),'--client-release',str(self.client_release),
              '--hostname',hostname,'--platform-path',platform_path,'--release-id',release_id]
        if plan_digest:args+=['--approve-plan-sha256',plan_digest.removeprefix('sha256:')]
        return self._execute([*args,command],'Cloudflare domain release adapter')

    def prepare_domain_release(self, *, site_dir, workspace, platform_path, hostname, release):
        # Firebase deploys a whole Hosting snapshot; plans must capture a stable
        # baseline across all sites, not just the selected site's domain.
        with mutation_lock(self.state_dir/'firebase-publication.lock',timeout_s=1):
            readiness=self.status_domain(hostname)
            if readiness.get('status')!='active' or readiness.get('ssl_status')!='active':
                raise ValueError('Selected domain must have active ownership and TLS')
            cf=self._domain_release_cli('plan',site_dir=site_dir,workspace=workspace/'cloudflare',hostname=hostname,
                platform_path=platform_path,release_id=release['release_id'])
            cf_plan=read(workspace/'cloudflare/publication-plan.json')
            if cf.get('deployment_digest')!=release['deployment_digest']:
                raise ValueError('Domain plan does not match the retained release')
            mirror=self._run_regru('mirror-plan',site_dir=site_dir,workspace=workspace/'regru')
            firebase=self._run_firebase('routing-plan',workspace=workspace/'firebase',
                provider_plan=workspace/'cloudflare/publication-plan.json',
                domain_bindings=(hostname+'='+platform_path,),domain_only=True)
            if mirror.get('deployment_digest')!=release['deployment_digest'] or firebase.get('descriptor_digest')!=cf_plan['routing_descriptor']['descriptor_digest']:
                raise ValueError('Domain delivery zones disagree on the selected release')
            plan={'schema':'adaos.public_site_zoned_domain_plan.v1','site_id':release['site_id'],
                'hostname':hostname,'platform_path':platform_path,'release_id':release['release_id'],
                'deployment_digest':release['deployment_digest'],
                'cloudflare_digest':cf['plan_sha256'],'mirror_digest':mirror['plan_sha256'],
                'firebase_digest':firebase['plan_sha256'],'descriptor_digest':firebase['descriptor_digest'],
                'pointer_digest':cf_plan['pointer']['pointer_digest'],
                'generation':cf_plan['pointer']['generation'],
                'site_dir':str(site_dir.resolve())}
            atomic_write_json(workspace/'publication-plan.json',plan)
        # Only the semantic target is returned to the node; provider paths and
        # implementation receipts stay in infrastructure-owned recovery state.
        return {'plan_digest':digest(plan),'deployment_digest':release['deployment_digest'],
                'plan':{k:plan[k] for k in ['site_id','hostname','release_id','deployment_digest','pointer_digest']}}

    def publish_domain_release(self, *, site_dir, workspace, hostname, plan_digest):
        with mutation_lock(self.state_dir/'firebase-publication.lock',timeout_s=1):
            plan=read(workspace/'publication-plan.json')
            if digest(plan)!=plan_digest or plan['hostname']!=hostname or plan['site_dir']!=str(site_dir.resolve()):
                raise ValueError('Reviewed domain publication plan changed')
            firebase_plan=read(workspace/'firebase/routing-plan.json')
            current=inventory(self.firebase_state/'current')
            firebase_done=current==firebase_plan['files']
            if not firebase_done and current!=firebase_plan['baseline_files']:
                raise DomainPreparationChanged('Firebase publication baseline changed; prepare a new activation plan')
            if not firebase_done:
                try:
                    self._run_firebase('routing-check',workspace=workspace/'firebase',
                        provider_plan=workspace/'cloudflare/publication-plan.json',plan_digest=plan['firebase_digest'],
                        domain_bindings=(hostname+'='+plan['platform_path'],),domain_only=True)
                except (OSError,ValueError,RuntimeError) as error:
                    raise DomainPreparationChanged('Firebase inputs changed before domain activation; prepare a new plan') from error
            try:
                self._domain_release_cli('check',site_dir=site_dir,workspace=workspace/'cloudflare',hostname=hostname,
                    platform_path=plan['platform_path'],release_id=plan['release_id'],plan_digest=plan['cloudflare_digest'])
            except (OSError,ValueError,RuntimeError) as error:
                raise DomainPreparationChanged('Cloudflare inputs changed before domain activation; prepare a new plan') from error
            # All immutable mirrors are confirmed before making the selected
            # hostname visible. No shared platform-path pointer is advanced.
            mirror=self._run_regru('mirror-apply',site_dir=site_dir,workspace=workspace/'regru',plan_digest=plan['mirror_digest'])
            if mirror.get('deployment_digest')!=plan['deployment_digest']:raise ValueError('Regional mirror differs from release')
            cf=self._domain_release_cli('apply',site_dir=site_dir,workspace=workspace/'cloudflare',hostname=hostname,
                platform_path=plan['platform_path'],release_id=plan['release_id'],plan_digest=plan['cloudflare_digest'])
            if cf.get('deployment_digest')!=plan['deployment_digest'] or cf.get('pointer_digest')!=plan['pointer_digest']:
                raise ValueError('Cloudflare domain activation differs from plan')
            if not firebase_done:
                firebase=self._run_firebase('routing-apply',workspace=workspace/'firebase',
                    provider_plan=workspace/'cloudflare/publication-plan.json',plan_digest=plan['firebase_digest'],
                    domain_bindings=(hostname+'='+plan['platform_path'],),domain_only=True)
                if firebase.get('descriptor_digest')!=plan['descriptor_digest']:raise ValueError('Firebase domain activation differs from plan')
            return {'ok':True,'hostname':hostname,'url':'https://'+hostname+'/',
                    'deployment_digest':plan['deployment_digest'],'pointer_digest':plan['pointer_digest'],'generation':plan['generation']}

    def observe_domain_release(self, *, site_dir, workspace, hostname):
        """Complete only a fully acknowledged Hosting snapshot plus exact CF binding.

        A partial activation stays pending for operator reconciliation; this
        observation never repeats a provider write or invents a Hosting receipt.
        """
        plan=read(workspace/'publication-plan.json');firebase=read(workspace/'firebase/routing-plan.json')
        if hostname!=plan['hostname']:return None
        current=inventory(self.firebase_state/'current')
        cf=self._domain_release_cli('status',site_dir=site_dir,workspace=workspace/'cloudflare',hostname=hostname,
            platform_path=plan['platform_path'],release_id=plan['release_id'])
        if cf.get('previous_matches') is True and current==firebase['baseline_files']:
            return {'not_applied':True}
        if cf.get('matches') is not True or current!=firebase['files']:return None
        return {'ok':True,'hostname':hostname,'url':'https://'+hostname+'/',
                'deployment_digest':plan['deployment_digest'],'pointer_digest':plan['pointer_digest'],'generation':plan['generation']}
