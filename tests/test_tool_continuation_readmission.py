import copy
import json
from types import SimpleNamespace
import time

import pytest

from adaos.services import tool_continuations as queue


@pytest.fixture
def recovery(tmp_path):
    source = tmp_path / 'src';source.mkdir()
    (source / 'handler.py').write_text('reviewed_revision = 2')
    manifest = tmp_path / 'resolved.json'
    manifest.write_text(json.dumps({'name':'sample','source':str(source),'tools':{'run':{'durable_replay':True}}}))
    status = {'resolved_manifest':str(manifest),'ready':True}
    manager = SimpleNamespace(dev_runtime_status=lambda _:status,runtime_status=lambda _:status)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda:tmp_path/'state'))
    binding = {'pin':{'manifest':'old-slot','source':'old-src','digest':'a'*64},
        'body':{'tool':'sample:run','dev':True,'arguments':{'photo_id':'owned','mask':{'points':[1,2]},'paid_request_id':'unchanged'}},
        'actor':{'type':'user','id':'owner'},'scope':{'webspace_id':'desktop-dev'},
        'identity':{'request_id':'same','idempotency_key':'same'},'headers':{},'interval':3}
    with queue._connect(queue._database(ctx)) as db:
        db.execute('INSERT INTO continuations(id,owner,key,binding,status,due,expires,error) VALUES(?,?,?,?,?,?,?,?)',
            ('one','owner','photo-run',json.dumps(binding),'blocked',0,time.time()+3600,'PermissionError: continuation_runtime_changed'))
    kwargs = dict(expected_digest='a'*64,target_digest=queue._runtime_pin(manager,'sample',True)['digest'],
                  operator='transport:test-operator',approval_ref='reviewed-change:123',reason='Owner authorized recovery after reviewed update.')
    return SimpleNamespace(ctx=ctx,manager=manager,status=status,source=source,manifest=manifest,binding=binding,kwargs=kwargs)


def row(f):
    with queue._connect(queue._database(f.ctx)) as db:return dict(db.execute('SELECT * FROM continuations').fetchone())


def test_inspect_then_apply_changes_only_pin_and_keeps_deadline_identity_and_paid_receipts(recovery):
    f=recovery;before=row(f)
    plan=queue.operator_readmit_runtime(f.ctx,f.manager,'one',**f.kwargs)
    assert plan['applied'] is False and row(f)==before
    with queue._connect(queue._database(f.ctx)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='continuation_readmissions'").fetchone()
    result=queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs)
    after=row(f);binding=json.loads(after['binding'])
    assert after['status']=='waiting' and after['expires']==before['expires']
    assert after['owner']==before['owner'] and after['key']==before['key']
    old=copy.deepcopy(binding);old['pin']=f.binding['pin']
    assert old==f.binding
    assert binding['pin']==queue._runtime_pin(f.manager,'sample',True)
    assert result['receipt']['operator']=='transport:test-operator'
    with queue._connect(queue._database(f.ctx)) as db:
        assert db.execute('SELECT count(*) FROM continuation_readmissions').fetchone()[0]==1
    again=queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs)
    assert again['idempotent'] and row(f)==after


@pytest.mark.parametrize('case',['old_digest','target_digest','source_changed','expired','running','completed','approval_block','deactivated','opt_out','authority'])
def test_readmission_requires_exact_review_and_cannot_wake_other_blocks(recovery,case):
    f=recovery;kwargs=dict(f.kwargs)
    if case=='old_digest':kwargs['expected_digest']='b'*64
    elif case=='target_digest':kwargs['target_digest']='b'*64
    elif case=='source_changed':(f.source/'handler.py').write_text('unreviewed = True')
    elif case=='authority':kwargs['approval_ref']=''
    elif case=='deactivated':f.status['deactivated']=True
    elif case=='opt_out':
        m=json.loads(f.manifest.read_text());m['tools']['run']['durable_replay']=False
        f.manifest.write_text(json.dumps(m));kwargs['target_digest']=queue._runtime_pin(f.manager,'sample',True)['digest']
    else:
        with queue._connect(queue._database(f.ctx)) as db:
            if case=='expired':db.execute('UPDATE continuations SET expires=0')
            elif case=='approval_block':db.execute("UPDATE continuations SET error='action_approval_required'")
            else:db.execute('UPDATE continuations SET status=?',(case,))
    before=row(f)
    with pytest.raises((ValueError,PermissionError)):
        queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)
    assert row(f)==before


def test_expired_runtime_pause_can_be_separately_renewed_with_exact_expiry(recovery):
    f=recovery
    with queue._connect(queue._database(f.ctx)) as db:
        db.execute("UPDATE continuations SET status='expired',expires=100")
    before=row(f)
    kwargs={**f.kwargs,'renew_ttl_s':3600,'expected_expiry':100}
    plan=queue.operator_readmit_runtime(f.ctx,f.manager,'one',**kwargs)
    assert row(f)==before and plan['receipt']['expires_before']==100
    started=time.time()
    receipt=queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)['receipt']
    after=row(f)
    assert started+3600 <= after['expires'] <= time.time()+3600
    assert receipt['expires_after']==after['expires'] and after['status']=='waiting'
    binding=json.loads(after['binding']);binding['pin']=f.binding['pin']
    assert binding==f.binding
    assert queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)['idempotent']
    assert row(f)==after


def test_long_renewal_requires_target_tool_opt_in_and_preserves_intent(recovery):
    f=recovery;before=row(f)
    kwargs={**f.kwargs,'renew_ttl_s':86400,'expected_expiry':before['expires']}
    with pytest.raises(ValueError,match='exceeds_declared_limit'):
        queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)
    assert row(f)==before
    manifest=json.loads(f.manifest.read_text())
    manifest['tools']['run']['continuation_max_ttl_seconds']=86400
    f.manifest.write_text(json.dumps(manifest))
    kwargs['target_digest']=queue._runtime_pin(f.manager,'sample',True)['digest']
    started=time.time()
    result=queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)
    after=row(f);binding=json.loads(after['binding']);binding['pin']=f.binding['pin']
    assert binding==f.binding and after['owner']==before['owner'] and after['key']==before['key']
    assert started+86400 <= after['expires'] <= time.time()+86400
    assert result['receipt']['renew_ttl_s']==86400
    assert queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**kwargs)['idempotent']


def test_narrower_target_cannot_retain_an_excessive_old_deadline(recovery):
    f=recovery
    with queue._connect(queue._database(f.ctx)) as db:
        db.execute('UPDATE continuations SET expires=?',(time.time()+86400,))
    before=row(f)
    with pytest.raises(ValueError,match='existing_deadline_exceeds_target_limit'):
        queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs)
    assert row(f)==before
    result=queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs,
        renew_ttl_s=3600,expected_expiry=before['expires'])
    assert result['receipt']['expires_after']<before['expires']


def test_ordinary_expiry_offers_review_and_keeps_frozen_binding(recovery):
    f = recovery
    with queue._connect(queue._database(f.ctx)) as db:
        binding = dict(f.binding, pin=queue._runtime_pin(f.manager, 'sample', True))
        db.execute("UPDATE continuations SET binding=?,status='waiting',expires=100,error=NULL", (json.dumps(binding),))
    assert queue._claim(queue._database(f.ctx), time.time()) is None
    before = row(f)
    review = queue._receipt(before)['next_action']
    assert review == {'kind':'review_deadline_renewal', 'continuation_id':'one',
                      'expected_digest':binding['pin']['digest'], 'expected_expiry':100}
    kwargs = {**f.kwargs, 'expected_digest':review['expected_digest']}
    with pytest.raises(ValueError, match='explicit_deadline_renewal_required'):
        queue.operator_readmit_runtime(f.ctx, f.manager, 'one', apply=True, **kwargs)
    with pytest.raises(ValueError, match='expiry_changed'):
        queue.operator_readmit_runtime(f.ctx, f.manager, 'one', apply=True, renew_ttl_s=300, expected_expiry=101, **kwargs)
    kwargs.update(renew_ttl_s=300, expected_expiry=review['expected_expiry'])
    assert not queue.operator_readmit_runtime(f.ctx, f.manager, 'one', **kwargs)['applied']
    assert row(f) == before
    receipt = queue.operator_readmit_runtime(f.ctx, f.manager, 'one', apply=True, **kwargs)['receipt']
    after = row(f)
    assert after['status'] == 'waiting' and after['binding'] == before['binding']
    assert 'next_action' not in queue._receipt(after)
    assert receipt['before_sha256'] == receipt['after_sha256']
    assert queue.operator_readmit_runtime(f.ctx, f.manager, 'one', apply=True, **kwargs)['idempotent']
    assert row(f) == after


@pytest.mark.parametrize('error',['authorization_window_expired','action_approval_required'])
def test_deadline_review_cannot_admit_new_code_or_other_blocks(recovery, error):
    f = recovery
    with queue._connect(queue._database(f.ctx)) as db:
        db.execute("UPDATE continuations SET status='expired',expires=100,error=?", (error,))
    before = row(f)
    with pytest.raises(ValueError, match='original_runtime|not_runtime_blocked'):
        queue.operator_readmit_runtime(f.ctx, f.manager, 'one', apply=True, renew_ttl_s=300, expected_expiry=100, **f.kwargs)
    assert row(f) == before


@pytest.mark.parametrize('ttl,expiry',[(7201,100),(-1,100),(True,100),(60,None),(60,float('nan')),(60,99)])
def test_renewal_requires_bounded_new_authority_and_exact_old_expiry(recovery,ttl,expiry):
    f=recovery
    with queue._connect(queue._database(f.ctx)) as db:db.execute('UPDATE continuations SET expires=100')
    before=row(f)
    with pytest.raises(ValueError):
        queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs,renew_ttl_s=ttl,expected_expiry=expiry)
    assert row(f)==before


def test_readmission_extends_old_audit_schema_without_rewriting_previous_receipts(recovery):
    f=recovery
    with queue._connect(queue._database(f.ctx)) as db:
        db.execute('CREATE TABLE continuation_readmissions(id TEXT PRIMARY KEY,continuation_id,old_digest,new_digest,operator,approval_ref,reason,created_at,before_sha256,after_sha256)')
        db.execute('INSERT INTO continuation_readmissions VALUES(?,?,?,?,?,?,?,?,?,?)',
            ('previous','retired','old','new','operator','original-approval','original-reason',1,'before','after'))
    queue.operator_readmit_runtime(f.ctx,f.manager,'one',apply=True,**f.kwargs)
    with queue._connect(queue._database(f.ctx)) as db:
        old=dict(db.execute("SELECT * FROM continuation_readmissions WHERE id='previous'").fetchone())
        assert old['reason']=='original-reason' and old['before_sha256']=='before'
        assert old['expires_before'] is None and old['expires_after'] is None
        assert db.execute('SELECT count(*) FROM continuation_readmissions').fetchone()[0]==2
