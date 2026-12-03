"""Root-owned immutable release library and independent domain assignments.

A release is a retained, validated whole bundle. A publication is a separate,
short-lived operation against one verified hostname, never the shared site head.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Mapping

from adaos.services.artifact_pipeline.storage import mutation_lock,MutationLockTimeout
from adaos.services.site_studio.contracts import digest,validate_contract
from adaos.services.public_site_root import PublicationRootError, identifier


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PublicSiteReleaseLibrary:
    def __init__(self, engine):
        self.engine = engine
        with engine._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS prepared_releases (
                    release_id TEXT PRIMARY KEY, subnet_id TEXT NOT NULL, site_id TEXT NOT NULL,
                    bundle_digest TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
                    UNIQUE(site_id, bundle_digest), UNIQUE(site_id, version));
                CREATE TABLE IF NOT EXISTS domain_publications (
                    hostname TEXT PRIMARY KEY, subnet_id TEXT NOT NULL, site_id TEXT NOT NULL,
                    body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS domain_publication_operations (
                    operation_id TEXT PRIMARY KEY, subnet_id TEXT NOT NULL, site_id TEXT NOT NULL,
                    request_digest TEXT NOT NULL, body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS domain_publication_pending ON domain_publication_operations
                    (site_id,json_extract(body,'$.hostname'),json_extract(body,'$.status'));
                CREATE INDEX IF NOT EXISTS domain_publication_status ON domain_publication_operations
                    (json_extract(body,'$.status'));
            """)

    def _site(self, db, subnet, site_id):
        row = db.execute('SELECT * FROM sites WHERE site_id=? AND subnet_id=?',
                         (identifier(site_id), subnet)).fetchone()
        if row is None:
            raise PublicationRootError('site_not_found', 'Site was not found.', 404)
        return row

    def _release(self, db, subnet, release_id):
        row = db.execute('SELECT body FROM prepared_releases WHERE release_id=? AND subnet_id=?',
                         (identifier(release_id), subnet)).fetchone()
        if row is None:
            raise PublicationRootError('release_not_found', 'Prepared release was not found.', 404)
        return json.loads(row[0])

    def _operation(self, db, subnet, operation_id):
        row = db.execute('SELECT body FROM domain_publication_operations WHERE operation_id=? AND subnet_id=?',
                         (identifier(operation_id), subnet)).fetchone()
        if row is None:
            raise PublicationRootError('publication_not_found', 'Domain publication was not found.', 404)
        return json.loads(row[0])

    @staticmethod
    def _save(db, operation):
        db.execute('UPDATE domain_publication_operations SET body=? WHERE operation_id=?',
                   (json.dumps(operation), operation['operation_id']))

    @staticmethod
    def _pending(db, site_id, hostname, excluding=''):
        return db.execute("SELECT operation_id FROM domain_publication_operations WHERE site_id=? AND json_extract(body,'$.hostname')=? AND json_extract(body,'$.status') IN ('publishing','reconciliation_required') AND operation_id!=? LIMIT 1",
                          (site_id,hostname,excluding)).fetchone()

    def seal(self, subnet: str, request: Mapping[str, Any], policy: Mapping[str, Any]):
        self.engine._policy(policy)
        operation_id = identifier(request.get('operation_id'))
        with mutation_lock(self.engine._path(operation_id)/'.operation.lock', timeout_s=1):
            with self.engine._db() as db:
                operation = self.engine._operation(db, subnet, operation_id)
                if operation.get('purpose') != 'release':
                    raise PublicationRootError('invalid_release_upload', 'Upload is not a prepared release.', 400)
                existing = db.execute('SELECT body FROM prepared_releases WHERE site_id=? AND bundle_digest=?',
                    (operation['site_id'], operation['manifest']['bundle_digest'])).fetchone()
                if existing:
                    operation.update(status='release_ready',release=json.loads(existing[0]))
                    self.engine._save(db,operation)
                    return {'release': json.loads(existing[0])}
                if operation['status'] != 'uploading':
                    raise PublicationRootError('release_pending', 'Release preparation needs reconciliation.')
            site_dir=self.engine._materialize(operation)
            manifest = operation['manifest']; authoring = operation.get('authoring') or {}
            projection=json.loads((site_dir/'site.projection.json').read_text('utf8'))
            retained_source_digest=projection['source_digest']
            if authoring.get('source_digest') is not None and authoring['source_digest']!=retained_source_digest:
                raise PublicationRootError('release_source_mismatch','Release source identity differs from its immutable projection.')
            with self.engine._db() as db:
                existing = db.execute('SELECT body FROM prepared_releases WHERE site_id=? AND bundle_digest=?',
                    (operation['site_id'],manifest['bundle_digest'])).fetchone()
                if existing:
                    operation.update(status='release_ready',release=json.loads(existing[0]))
                    self.engine._save(db,operation)
                    return {'release':json.loads(existing[0])}
                version = db.execute('SELECT coalesce(max(version),0)+1 FROM prepared_releases WHERE site_id=?',
                                     (operation['site_id'],)).fetchone()[0]
                release = {'schema': 'adaos.public_site_prepared_release.v1',
                    'release_id': operation_id, 'site_id': operation['site_id'], 'version': version,
                    'prepared_at': now(), 'status': 'ready', 'platform_path': operation['platform_path'],
                    'revision_id': authoring.get('revision_id'), 'source_digest': retained_source_digest,
                    **{key: manifest[key] for key in ['bundle_digest','deployment_digest','projection_digest','component_set_digest','renderer_abi']},
                    'artifact_count': len(manifest['artifacts']),
                    'size_bytes': sum(a['size_bytes'] for a in manifest['artifacts'])}
                validate_contract('public_site_prepared_release.v1.schema.json',release)
                db.execute('INSERT INTO prepared_releases VALUES(?,?,?,?,?,?)',
                    (operation_id, subnet, operation['site_id'], manifest['bundle_digest'], version, json.dumps(release)))
                operation.update(status='release_ready', release=release)
                self.engine._save(db, operation)
            return {'release': release}

    def list(self, subnet: str, request: Mapping[str, Any]):
        site_id = identifier(request.get('site_id')); offset=request.get('offset',0); limit=request.get('limit',50)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise PublicationRootError('invalid_pagination', 'Invalid release pagination.', 400)
        # Refresh only this owner's retained intents, and only by provider
        # observation. This makes an explicit UI refresh useful after a lost ACK.
        with self.engine._db() as db:
            candidates=db.execute("SELECT operation_id FROM domain_publication_operations WHERE site_id=? AND subnet_id=? AND json_extract(body,'$.status') IN ('publishing','reconciliation_required') LIMIT 20",(site_id,subnet)).fetchall()
        for candidate in candidates:
            try:self.status(subnet,{'operation_id':candidate[0]})
            except (OSError,ValueError,RuntimeError):pass
        with self.engine._db() as db:
            owner=db.execute('SELECT subnet_id FROM sites WHERE site_id=?',(site_id,)).fetchone()
            if owner is None:
                return {'schema':'adaos.public_site_release_library.v1','site_id':site_id,'items':[],'total':0,'next_offset':None,'domains':[]}
            self._site(db,subnet,site_id)
            rows=db.execute('SELECT body FROM prepared_releases WHERE site_id=? AND subnet_id=? ORDER BY version DESC LIMIT ? OFFSET ?',
                            (site_id,subnet,limit+1,offset)).fetchall()
            total=db.execute('SELECT count(*) FROM prepared_releases WHERE site_id=? AND subnet_id=?',(site_id,subnet)).fetchone()[0]
            domains=db.execute("SELECT hostname FROM domains WHERE site_id=? AND subnet_id=? AND status='active' ORDER BY hostname",(site_id,subnet)).fetchall()
            assignments={r['hostname']:json.loads(r['body']) for r in db.execute('SELECT hostname,body FROM domain_publications WHERE site_id=? AND subnet_id=?',(site_id,subnet))}
            hosting_pending=self.engine.hosting_write_pending(db)
            targets=[]
            for row in domains:
                pending=self._pending(db,site_id,row[0])
                targets.append({'hostname':row[0],**assignments.get(row[0],{'assignment_digest':None,'release_id':None,'version':None}),
                    'publication_pending':bool(pending),'pending_operation_id':pending[0] if pending else None})
        reader_ready=getattr(self.engine.delivery,'domain_reader_ready',lambda:True)()
        return {'schema':'adaos.public_site_release_library.v1','site_id':site_id,'can_publish':reader_ready and not hosting_pending,
                'reason_code':'publication_reconciliation_required' if hosting_pending else None if reader_ready else 'domain_delivery_update_required',
                'items':[json.loads(r[0]) for r in rows[:limit]],'total':total,
                'next_offset':offset+limit if len(rows)>limit else None,
                'domains':targets}

    def prepare(self, subnet: str, request: Mapping[str, Any], policy: Mapping[str, Any]):
        self.engine._policy(policy)
        self.engine._policy(policy,'custom_domains')
        operation_id=identifier(request.get('operation_id')); site_id=identifier(request.get('site_id'))
        release_id=identifier(request.get('release_id')); hostname=str(request.get('hostname') or '').lower().rstrip('.')
        intent={k:request.get(k) for k in ['site_id','release_id','hostname','expected_assignment_digest']}
        intent_digest=digest(intent)
        with mutation_lock(self.engine.root/'domain-locks'/(digest(hostname)[7:]+'.lock'),timeout_s=1):
            with self.engine._db() as db:
                site=self._site(db,subnet,site_id); release=self._release(db,subnet,release_id)
                if release['site_id']!=site_id:
                    raise PublicationRootError('release_site_mismatch','Release belongs to another site.',403)
                domain=db.execute("SELECT * FROM domains WHERE hostname=? AND subnet_id=? AND site_id=? AND status='active'",(hostname,subnet,site_id)).fetchone()
                if domain is None:
                    raise PublicationRootError('domain_not_active','Choose an active verified domain of this site.',403)
                old=db.execute('SELECT * FROM domain_publication_operations WHERE operation_id=?',(operation_id,)).fetchone()
                if old:
                    if old['subnet_id']!=subnet or old['request_digest']!=intent_digest:
                        raise PublicationRootError('operation_conflict','Domain publication identity is already bound.')
                    return self._view(json.loads(old['body']))
                if self._pending(db,site_id,hostname):
                    raise PublicationRootError('publication_pending','Previous domain publication needs reconciliation before a new operation.')
                if self.engine.hosting_write_pending(db):
                    raise PublicationRootError('publication_pending','Hosting publication needs reconciliation before another activation.')
                assignment=db.execute('SELECT body FROM domain_publications WHERE hostname=?',(hostname,)).fetchone()
                previous=json.loads(assignment[0]) if assignment else None
                if request.get('expected_assignment_digest') != (previous or {}).get('assignment_digest'):
                    raise PublicationRootError('domain_assignment_changed','Domain version changed; refresh its state before publishing.')
                operation={'operation_id':operation_id,'site_id':site_id,'hostname':hostname,
                    'release':release,'expected_assignment_digest':request.get('expected_assignment_digest'),
                    'previous_assignment':previous,'status':'preparing','created_at':now()}
                db.execute('INSERT INTO domain_publication_operations VALUES(?,?,?,?,?)',(operation_id,subnet,site_id,intent_digest,json.dumps(operation)))
            workspace=self.engine.root/'domain-publications'/operation_id
            try:
                if not getattr(self.engine.delivery,'domain_reader_ready',lambda:True)():
                    raise PublicationRootError('domain_delivery_update_required','Domain delivery reader update is required before publication.',503)
                prepared=self.engine.delivery.prepare_domain_release(
                    site_dir=self.engine._path(release_id)/'site',workspace=workspace,
                    platform_path=site['platform_path'],hostname=hostname,release=release)
            except BaseException:
                operation['status']='prepare_failed'
                with self.engine._db() as db:self._save(db,operation)
                raise
            if prepared.get('deployment_digest')!=release['deployment_digest']:
                raise PublicationRootError('provider_plan_mismatch','Domain plan differs from the retained release.')
            operation.update(status='prepared',plan_digest=prepared['plan_digest'],plan=prepared['plan'])
            with self.engine._db() as db:self._save(db,operation)
            return self._view(operation)

    def commit(self, subnet: str, request: Mapping[str, Any], policy: Mapping[str, Any]):
        self.engine._policy(policy)
        self.engine._policy(policy,'custom_domains')
        if request.get('confirmed') is not True:
            raise PublicationRootError('confirmation_required','Domain publication requires explicit confirmation.',400)
        operation_id=identifier(request.get('operation_id'))
        with self.engine._db() as db:operation=self._operation(db,subnet,operation_id)
        if request.get('plan_digest')!=operation.get('plan_digest'):
            raise PublicationRootError('publication_plan_conflict','Reviewed domain plan does not match.')
        if operation['status']=='published':return self._view(operation)
        if not getattr(self.engine.delivery,'domain_reader_ready',lambda:True)():
            raise PublicationRootError('domain_delivery_update_required','Domain delivery reader update is required before publication.',503)
        with mutation_lock(self.engine.root/'domain-locks'/(digest(operation['hostname'])[7:]+'.lock'),timeout_s=1):
            with self.engine._db() as db:
                operation=self._operation(db,subnet,operation_id)
                if request.get('plan_digest')!=operation.get('plan_digest'):
                    raise PublicationRootError('publication_plan_conflict','Reviewed domain plan does not match.')
                if operation['status']=='published':return self._view(operation)
                if operation['status']!='prepared':
                    raise PublicationRootError('publication_pending','Domain publication needs reconciliation; it will not be repeated.')
                if self._pending(db,operation['site_id'],operation['hostname'],operation_id):
                    raise PublicationRootError('publication_pending','Previous domain publication needs reconciliation before another activation.')
                if self.engine.hosting_write_pending(db,excluding_operation=operation_id):
                    raise PublicationRootError('publication_pending','Hosting publication needs reconciliation before another activation.')
                current=db.execute('SELECT body FROM domain_publications WHERE hostname=?',(operation['hostname'],)).fetchone()
                current_digest=json.loads(current[0]).get('assignment_digest') if current else None
                if current_digest!=operation['expected_assignment_digest']:
                    raise PublicationRootError('domain_assignment_changed','Another publication changed this domain.')
                occupied={r[0] for r in db.execute('SELECT DISTINCT site_id FROM occupancy WHERE subnet_id=?',(subnet,))}
                limit=policy.get('published_sites_limit')
                if limit is not None and operation['site_id'] not in occupied and len(occupied)>=int(limit):
                    raise PublicationRootError('site_studio_site_limit_exhausted','Published-site allowance is full.')
                db.execute('INSERT INTO occupancy VALUES(?,?,?,?,?) ON CONFLICT(site_id,environment) DO UPDATE SET operation_id=excluded.operation_id,status=excluded.status',
                    (operation['site_id'],'host:'+operation['hostname'],subnet,operation_id,'reserved'))
                operation['status']='publishing'; self._save(db,operation)
            try:
                receipt=self.engine.delivery.publish_domain_release(
                    site_dir=self.engine._path(operation['release']['release_id'])/'site',
                    workspace=self.engine.root/'domain-publications'/operation_id,
                    hostname=operation['hostname'],plan_digest=operation['plan_digest'])
                if receipt.get('deployment_digest')!=operation['release']['deployment_digest']:
                    raise PublicationRootError('provider_receipt_mismatch','Domain receipt differs from the selected release.')
            except BaseException as error:
                with self.engine._db() as db:
                    operation['status']='reprepare_required' if getattr(error,'publication_effects_started',True) is False else 'reconciliation_required'
                    if operation['status']=='reprepare_required':
                        db.execute("DELETE FROM occupancy WHERE operation_id=? AND status='reserved'",(operation_id,))
                    self._save(db,operation)
                raise
            return self._finish(subnet,operation,receipt)

    def _finish(self,subnet,operation,receipt):
        assignment={'hostname':operation['hostname'],'site_id':operation['site_id'],
                **operation['release'],'published_at':now(),'operation_id':operation['operation_id'],
                'schema':'adaos.public_site_domain_assignment.v1','status':'published',
                'pointer_digest':receipt.get('pointer_digest'),'generation':receipt.get('generation'),
                'rollback_target':{k:operation['previous_assignment'][k] for k in ['deployment_digest','projection_digest','component_set_digest','renderer_abi']} if operation.get('previous_assignment') else None,
                'previous_release_id':(operation.get('previous_assignment') or {}).get('release_id')}
        assignment['assignment_digest']=digest(assignment)
        operation.update(status='published',receipt=receipt,assignment=assignment)
        with self.engine._db() as db:
            previous=db.execute('SELECT body FROM domain_publications WHERE hostname=?',(operation['hostname'],)).fetchone()
            if previous:
                previous=json.loads(previous[0])
                if previous.get('operation_id')==operation['operation_id']:
                    operation['assignment']=previous;self._save(db,operation);return self._view(operation)
                if previous.get('assignment_digest')!=operation['expected_assignment_digest']:
                    raise PublicationRootError('domain_assignment_changed','Domain assignment differs from the publication being reconciled.')
            db.execute('INSERT INTO domain_publications VALUES(?,?,?,?) ON CONFLICT(hostname) DO UPDATE SET body=excluded.body',
                (operation['hostname'],subnet,operation['site_id'],json.dumps(assignment)))
            db.execute('UPDATE sites SET verified=1 WHERE site_id=?',(operation['site_id'],))
            db.execute("UPDATE occupancy SET status='published' WHERE site_id=? AND environment=?",(operation['site_id'],'host:'+operation['hostname']))
            self._save(db,operation)
        return self._view(operation)

    def status(self,subnet,request):
        with self.engine._db() as db:operation=self._operation(db,subnet,request.get('operation_id'))
        observe=getattr(self.engine.delivery,'observe_domain_release',None)
        if operation['status'] in {'publishing','reconciliation_required'} and callable(observe):
            try:
                with mutation_lock(self.engine.root/'domain-locks'/(digest(operation['hostname'])[7:]+'.lock'),timeout_s=1):
                    with self.engine._db() as db:operation=self._operation(db,subnet,operation['operation_id'])
                    if operation['status']=='published':return self._view(operation)
                    receipt=observe(site_dir=self.engine._path(operation['release']['release_id'])/'site',
                        workspace=self.engine.root/'domain-publications'/operation['operation_id'],hostname=operation['hostname'])
                    if receipt and receipt.get('deployment_digest')==operation['release']['deployment_digest']:
                        return self._finish(subnet,operation,receipt)
                    operation['status']='reprepare_required' if receipt and receipt.get('not_applied') else 'reconciliation_required'
                    with self.engine._db() as db:
                        if operation['status']=='reprepare_required':
                            db.execute("DELETE FROM occupancy WHERE operation_id=? AND status='reserved'",(operation['operation_id'],))
                        self._save(db,operation)
            except MutationLockTimeout:
                pass # The original writer still owns this operation.
        return self._view(operation)

    @staticmethod
    def _view(operation):
        return {key:operation[key] for key in ['operation_id','site_id','hostname','release','status','created_at','plan_digest','plan','receipt','assignment'] if key in operation}
