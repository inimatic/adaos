"""Core AI ownership and bounded, idempotent foreground inference.

M1 is owner-only: an app capability never delegates the owner's subscription to
another user. CBS selects an implementation; it does not grant access to it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from functools import partial
from pathlib import Path
from uuid import uuid4
import psutil
from cryptography.fernet import Fernet, InvalidToken

from adaos.ports.ai import AIProvider
from .chatgpt import AccountError, ChatGPTAccount
from .store import AIStore

RESOURCE_REF = 'ai-resource:personal-chatgpt'
TERMINAL = frozenset(('completed', 'failed', 'cancelled', 'interrupted'))
_SERVICES = {}
_LOCK = threading.Lock()


def _validate_builder_image_input(rows):
    from adaos.sdk.llm.media import image_input

    screenshot_count = 0
    prefix = 'data:image/png;base64,'
    for row in rows:
        parts = row['content']
        if isinstance(parts, str):
            continue
        if row['role'] != 'user' or not isinstance(parts, list) or not parts:
            raise ValueError('ai_builder_image_user_content_required')
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError('ai_builder_image_part_invalid')
            if (part.get('type') == 'input_text' and set(part) == {'type', 'text'}
                    and isinstance(part.get('text'), str)):
                continue
            data_url = part.get('image_url')
            if (part.get('type') != 'input_image' or set(part) != {'type', 'image_url', 'detail'}
                    or part.get('detail') not in ('auto', 'low', 'high')
                    or not isinstance(data_url, str) or not data_url.startswith(prefix)
                    or len(data_url) > 256 * 1024):
                raise ValueError('ai_builder_inline_png_required')
            image_input(base64.b64decode(data_url[len(prefix):], validate=True), media_type='image/png',
                        detail=part['detail'])
            screenshot_count += 1
    if not 1 <= screenshot_count <= 3:
        raise ValueError('ai_builder_screenshot_count_invalid')


class _Cancellation(threading.Event):
    """Observe cancellation from another Hub worker without polling on each token."""
    def __init__(self, store, job_id):
        super().__init__()
        self.store, self.job_id, self.next_check = store, job_id, 0.0

    def is_set(self):
        if not super().is_set() and time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + .25
            with self.store.db() as db:
                row = db.execute("SELECT cancel_requested FROM attempts WHERE id=?", (self.job_id,)).fetchone()
            if row and row[0]:
                self.set()
        return super().is_set()


class AIService:
    def __init__(self, root: Path, owner_ref: str, *, provider: AIProvider | None = None, bus=None, queue_cipher=None):
        self.owner_ref = owner_ref
        self.store = AIStore(root)
        from adaos.services.eventbus import emit
        notify = partial(emit, bus, 'ai.connection.changed', {}, 'core.ai') if bus is not None else None
        self.provider = provider or ChatGPTAccount(self.store, on_connection_changed=notify)
        self.lock = threading.RLock()
        self.running = {}
        self.timer = None
        self.next_worker_check = 0.0
        self.worker_birth = int(psutil.Process().create_time() * 1000)
        vault = getattr(self.provider, 'vault', None)
        self._get_cipher = getattr(vault, 'queue_cipher', None)
        if self._get_cipher is None:
            # Injected provider adapters can supply a durable test/adapter key.
            cipher = queue_cipher or Fernet(Fernet.generate_key())
            self._get_cipher = lambda: cipher
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._recover_workers(db)
            db.execute("UPDATE attempts SET status='interrupted',error='ai_queued_input_unavailable' WHERE status='queued' AND id NOT IN (SELECT id FROM waiting_inputs)")
            db.execute("DELETE FROM waiting_inputs WHERE id IN (SELECT id FROM attempts WHERE status NOT IN ('running','queued'))")
        self._pump()

    def _recover_workers(self, db):
        for row in db.execute("SELECT id,worker_pid,worker_birth FROM attempts WHERE status='running'"):
            try:
                alive = row['worker_pid'] and int(psutil.Process(row['worker_pid']).create_time() * 1000) == row['worker_birth']
            except psutil.NoSuchProcess:
                alive = False
            except psutil.AccessDenied:
                continue
            if not alive:
                db.execute("UPDATE attempts SET status='interrupted',error='core_restarted_no_automatic_retry' WHERE id=?", (row['id'],))
                db.execute("DELETE FROM waiting_inputs WHERE id=?", (row['id'],))
        self.next_worker_check = time.monotonic() + 15

    def authorize(self, principal: str):
        if principal != self.owner_ref:
            raise PermissionError('ai_personal_resource_owner_required')

    def status(self, principal: str):
        self.authorize(principal)
        status = self.provider.status()
        with self.store.db() as db:
            window = db.execute('SELECT reset FROM provider_windows WHERE binding=? AND (reset IS NULL OR reset>?)',
                                (status.get('binding_ref'), time.time())).fetchone()
        return {**status, 'provider_window': {'state':'exhausted','retry_at':window['reset']} if window else None,
                'resource_ref': RESOURCE_REF,
                'credential_owner': self.owner_ref, 'funding_source': 'personal_subscription',
                'provider': 'openai.chatgpt', 'sharing': 'owner_only',
                'legacy_migration_available': bool(getattr(self, 'legacy_root', None)
                    and (self.legacy_root / 'files/chatgpt-session.enc').is_file()),
                'management_application': 'subscription_status'}

    def submit(self, principal: str, consumer: str, request_id: str, request: dict):
        self.authorize(principal)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
            raise ValueError('ai_request_id_required')
        if not isinstance(consumer, str) or not 1 <= len(consumer) <= 200:
            raise ValueError('ai_consumer_required')
        allowed = {'resource_ref', 'model', 'inputs', 'instructions', 'expected_binding',
                   'web_search', 'reasoning_effort', 'text', 'toolset', 'provider_call_limit'}
        if not isinstance(request, dict) or set(request) - allowed:
            raise ValueError('ai_unsupported_request_fields')
        if request.get('resource_ref') != RESOURCE_REF:
            raise ValueError('ai_resource_not_found')
        if not isinstance(request.get('model'), str) or not request['model'].strip():
            raise ValueError('ai_explicit_model_required')
        if not isinstance(request.get('expected_binding'), str) or not request['expected_binding']:
            raise ValueError('ai_connection_binding_required')
        inputs = request.get('inputs')
        if not isinstance(inputs, list) or any(not isinstance(row, dict) or set(row) != {'role', 'content'}
                or row.get('role') not in ('user', 'assistant', 'developer') for row in inputs):
            raise ValueError('ai_text_input_array_required')
        if any(not isinstance(row['content'], str) for row in inputs):
            from adaos.services.policy.invocation import current_invocation

            if consumer != 'skill:builder_skill' or not (current_invocation() or {}).get('request_id'):
                raise ValueError('ai_text_input_array_required')
            _validate_builder_image_input(inputs)
        if not isinstance(request.get('instructions', ''), str) or type(request.get('web_search', False)) is not bool:
            raise ValueError('ai_invalid_request')
        if 'reasoning_effort' in request and (not isinstance(request['reasoning_effort'], str) or not 1 <= len(request['reasoning_effort']) <= 40):
            raise ValueError('ai_invalid_reasoning_effort')
        if 'text' in request and not isinstance(request['text'], dict):
            raise ValueError('ai_invalid_text_format')
        if 'provider_call_limit' in request:
            if consumer!='skill:builder_skill':
                raise ValueError('ai_builder_provider_call_limit_consumer_required')
            if type(request['provider_call_limit']) is not int or not 1<=request['provider_call_limit']<=4:
                raise ValueError('ai_builder_provider_call_limit_invalid')
        encoded = json.dumps(request, sort_keys=True, ensure_ascii=False).encode('utf-8')
        if len(encoded) > 1024 * 1024:
            raise ValueError('ai_input_capacity_exceeded')
        fingerprint = hashlib.sha256(encoded).hexdigest()
        # Freeze caller-owned lists/dicts before the asynchronous provider turn.
        request = json.loads(encoded)
        # Replay lookup is read-only even when a toolset is now disabled. Root
        # admission must not hold the job/cancellation lock across network I/O.
        with self.lock, self.store.db() as db:
            previous = db.execute('SELECT * FROM attempts WHERE principal=? AND consumer=? AND request_id=?',
                (principal, consumer, request_id)).fetchone()
            if previous:
                if previous['digest'] != fingerprint:
                    raise ValueError('ai_idempotency_conflict')
                return self._snapshot(previous, db)
        if request['expected_binding'] != self.provider.binding_ref():
            raise AccountError('ai_connection_changed')
        toolset = None
        tool_budget = {}
        if consumer == 'skill:builder_skill':
            from adaos.services.policy.invocation import current_invocation
            invocation_id = (current_invocation() or {}).get('request_id')
            if 'provider_call_limit' in request and not invocation_id:
                raise ValueError('ai_builder_verified_invocation_required')
            if invocation_id:
                limit = int(os.getenv('ADAOS_AI_BUILDER_PROVIDER_CALL_LIMIT', '4'))
                if not 1 <= limit <= 4:
                    raise ValueError('ai_builder_provider_call_limit_invalid')
                limit=min(limit,request.get('provider_call_limit',limit))
                tool_budget = {'turn_scope': hashlib.sha256(str(invocation_id).encode()).hexdigest(),
                    'reserved_provider_calls': 1, 'provider_call_limit': limit}
        if 'toolset' in request:
            if request.get('web_search'):
                raise ValueError('ai_toolset_cannot_mix_web_search')
            from .tool_loop import prepare_toolset
            from adaos.services.policy.invocation import current_invocation
            invocation_id = (current_invocation() or {}).get('request_id')
            if not invocation_id:
                raise ValueError('ai_toolset_verified_invocation_required')
            toolset = prepare_toolset(request['toolset'], consumer)
            # The tool loop has its own two-call bound, while interpretation,
            # generation and repair share the enclosing trusted turn's budget.
            # Replacing that budget with two made every S2+MCP generation fail
            # after its already reserved interpretation call.
            tool_budget = {**tool_budget, 'turn_scope': hashlib.sha256(str(invocation_id).encode()).hexdigest(),
                'reserved_provider_calls': toolset.max_provider_calls,
                'provider_call_limit': tool_budget.get('provider_call_limit', toolset.max_provider_calls)}
        with self.lock, self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM attempts WHERE principal=? AND consumer=? AND request_id=?',
                                  (principal, consumer, request_id)).fetchone()
            if previous:
                if previous['digest'] != fingerprint:
                    raise ValueError('ai_idempotency_conflict')
                return self._snapshot(previous, db)
            if request['expected_binding'] != self.provider.binding_ref():
                raise AccountError('ai_connection_changed')
            from adaos.services.runtime_lifecycle import is_draining
            if is_draining():
                raise ValueError('ai_draining')
            if db.execute("SELECT count(*) FROM attempts WHERE status IN ('queued','running')").fetchone()[0] >= 32:
                raise ValueError('ai_queue_capacity_exhausted')
            if db.execute('SELECT count(*) FROM attempts').fetchone()[0] >= 5000:
                raise ValueError('ai_attempt_retention_capacity_exceeded')
            if tool_budget:
                reserved, limit = 0, tool_budget['provider_call_limit']
                for row in db.execute('SELECT telemetry FROM attempts WHERE principal=? AND consumer=?', (principal, consumer)):
                    previous_budget = json.loads(row['telemetry'])
                    if previous_budget.get('turn_scope') == tool_budget['turn_scope']:
                        reserved += previous_budget.get('reserved_provider_calls', 1)
                        limit = min(limit, previous_budget.get('provider_call_limit', limit))
                if reserved + tool_budget['reserved_provider_calls'] > limit:
                    raise ValueError('ai_toolset_turn_budget_exhausted' if toolset else 'ai_builder_turn_budget_exhausted')
            job_id = 'ai-' + uuid4().hex
            db.execute('INSERT INTO attempts(id,principal,consumer,request_id,digest,binding,status,created,telemetry) VALUES (?,?,?,?,?,?,?,?,?)',
                       (job_id, principal, consumer, request_id, fingerprint, request['expected_binding'], 'queued', time.time(), json.dumps(tool_budget)))
            db.execute('INSERT INTO waiting_inputs(id,envelope) VALUES (?,?)', (job_id, self._get_cipher().encrypt(encoded)))
        self._pump()
        return self.job(principal, consumer, job_id)

    def _pump(self):
        from adaos.services.runtime_lifecycle import is_draining
        if is_draining():
            return
        with self.lock, self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            if time.monotonic() >= self.next_worker_check:
                self._recover_workers(db)
            db.execute('DELETE FROM provider_windows WHERE reset IS NOT NULL AND reset<=?', (now,))
            db.execute("""UPDATE attempts SET wait_reason=CASE WHEN binding IN (SELECT binding FROM provider_windows)
                OR id IN (SELECT id FROM waiting_inputs WHERE eligible>?) THEN 'provider' ELSE 'processing' END WHERE status='queued'""", (now,))
            active = db.execute("SELECT count(*) FROM attempts WHERE status='running'").fetchone()[0]
            eligible = db.execute("""SELECT a.*,q.envelope FROM attempts a JOIN waiting_inputs q ON q.id=a.id
                WHERE a.status='queued' AND a.principal=? AND q.eligible<=? AND
                NOT EXISTS (SELECT 1 FROM provider_windows w WHERE w.binding=a.binding)
                ORDER BY a.created,a.rowid LIMIT ?""", (self.owner_ref,now,max(0,4-active))).fetchall()
            workers = []
            for row in eligible:
                try:
                    raw = self._get_cipher().decrypt(row['envelope'])
                    if hashlib.sha256(raw).hexdigest() != row['digest']:
                        raise InvalidToken
                    request = json.loads(raw)
                    if request['expected_binding'] != self.provider.binding_ref():
                        raise AccountError('ai_connection_changed')
                    from .tool_loop import prepare_toolset
                    tools = prepare_toolset(request['toolset'], row['consumer']) if 'toolset' in request else None
                except (InvalidToken, ValueError, KeyError):
                    db.execute("UPDATE attempts SET status='interrupted',error='ai_queued_input_or_binding_changed',wait_reason=NULL WHERE id=?", (row['id'],))
                    db.execute('DELETE FROM waiting_inputs WHERE id=?',(row['id'],))
                    continue
                event = _Cancellation(self.store, row['id'])
                db.execute("UPDATE attempts SET status='running',worker_pid=?,worker_birth=?,wait_reason=NULL WHERE id=?",
                           (os.getpid(), self.worker_birth, row['id']))
                workers.append((row['id'],request,event,tools,json.loads(row['telemetry'])))
            pending = db.execute("SELECT 1 FROM attempts WHERE status='queued' LIMIT 1").fetchone()
            db.commit()
            for args in workers:
                self.running[args[0]] = args[2]
                threading.Thread(target=self._admitted_work, args=args, daemon=True, name='core-ai-inference').start()
            if pending and self.timer is None:
                def wake():
                    with self.lock:
                        self.timer = None
                    self._pump()
                self.timer = threading.Timer(2, wake)
                self.timer.daemon = True
                self.timer.start()
            elif not pending and self.timer is not None:
                self.timer.cancel()
                self.timer = None

    def _admitted_work(self, job_id, request, event, toolset, tool_budget):
        from adaos.services.runtime_lifecycle import admit_runtime_work
        retry_at = None
        admitted = False
        try:
            with admit_runtime_work('ai.personal_inference', job_id) as admitted:
                if admitted:
                    retry_at = self._work(job_id, request, event, toolset, tool_budget)
        finally:
            # Release the drain lease before another worker can admit this ID.
            with self.lock, self.store.db() as db:
                if not admitted or retry_at is not None:
                    eligible = retry_at if retry_at is not None else time.time() + 2
                    db.execute('UPDATE waiting_inputs SET eligible=?,retries=retries+? WHERE id=?',
                               (eligible, int(retry_at is not None), job_id))
                    db.execute("""UPDATE attempts SET status=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE 'queued' END,
                        wait_reason=?,worker_pid=NULL,worker_birth=NULL WHERE id=? AND status='running'""",
                               ('provider' if retry_at is not None else 'processing', job_id))
                db.execute("""DELETE FROM waiting_inputs WHERE id=? AND id IN
                    (SELECT id FROM attempts WHERE status NOT IN ('running','queued'))""", (job_id,))
                self.running.pop(job_id, None)
            self._pump()

    @staticmethod
    def _snapshot(row, db):
        wait_reason = row['wait_reason'] if row['status'] == 'queued' else None
        resume = {}
        if wait_reason == 'provider' and db.execute(
            'SELECT 1 FROM provider_windows WHERE binding=? AND reset IS NULL', (row['binding'],)
        ).fetchone():
            resume['resume_action'] = 'verify_personal_access'
        return {**resume, 'job_id': row['id'], 'status': row['status'], 'wait_reason': wait_reason,
                'output_text': row['output'],
                'citations': json.loads(row['citations']), 'usage': json.loads(row['usage']),
                'error': row['error'], 'input_digest': row['digest'], 'binding_ref': row['binding'],
                'resource_ref': RESOURCE_REF, 'funding_source': 'personal_subscription',
                'cost_basis': 'subscription_usage_not_api_billing',
                'tool_telemetry': json.loads(row['telemetry'])}

    def job(self, principal, consumer, job_id):
        self.authorize(principal)
        with self.store.db() as db:
            row = db.execute('SELECT * FROM attempts WHERE id=? AND principal=? AND consumer=?',
                             (job_id, principal, consumer)).fetchone()
            if row is None:
                raise KeyError('ai_attempt_not_found')
            return self._snapshot(row, db)

    def execution_snapshot(self, principal, consumer, job_id):
        """Observe the anchor's exact consumer/owner cohort, not a closed turn."""
        self.authorize(principal)
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 200:
            raise ValueError('ai_job_id_required')
        from .execution_snapshot import execution_scope_snapshot
        with self.store.db() as db:
            db.execute('BEGIN')  # Anchor and cohort share one SQLite read snapshot.
            return execution_scope_snapshot(db, principal=principal, consumer=consumer, job_id=job_id)

    def cancel(self, principal, consumer, job_id):
        self.job(principal, consumer, job_id)
        with self.lock, self.store.db() as db:
            updated=db.execute("UPDATE attempts SET status='cancelled',wait_reason=NULL WHERE id=? AND status='queued'",(job_id,))
            if updated.rowcount:
                db.execute('DELETE FROM waiting_inputs WHERE id=?',(job_id,))
            else:
                db.execute("UPDATE attempts SET cancel_requested=1 WHERE id=? AND status='running'",(job_id,))
            event = self.running.get(job_id)
            if event:
                event.set()
        return self.job(principal, consumer, job_id)

    def disconnect(self, principal):
        self.authorize(principal)
        with self.lock:
            for event in self.running.values():
                event.set()
            with self.store.db() as db:
                db.execute("DELETE FROM waiting_inputs WHERE id IN (SELECT id FROM attempts WHERE status='queued')")
                db.execute("UPDATE attempts SET status='cancelled',wait_reason=NULL WHERE status='queued'")
                db.execute("UPDATE attempts SET cancel_requested=1 WHERE status='running'")
                db.execute("DELETE FROM provider_windows")
            return self.provider.disconnect()

    def _update(self, job_id, **fields):
        with self.store.db() as db:
            db.execute('UPDATE attempts SET ' + ','.join(key + '=?' for key in fields) + ' WHERE id=?',
                       (*fields.values(), job_id))

    def _work(self, job_id, request, event, toolset=None, tool_budget=None):
        try:
            if event.is_set():
                self._update(job_id, status='cancelled')
                return
            if toolset is not None:
                from .tool_loop import run_tool_loop
                output = run_tool_loop(self.provider, request, event, toolset,
                    on_usage=lambda usage: self._update(job_id, usage=json.dumps(_usage(usage))),
                    on_telemetry=lambda receipt: self._update(job_id, telemetry=json.dumps({**(tool_budget or {}), **receipt})))
                self._update(job_id, output=output, status='cancelled' if event.is_set() else 'completed')
                return
            options = {key: request[key] for key in ('expected_binding', 'reasoning_effort', 'web_search', 'text') if key in request}
            receipt = {**(tool_budget or {}), 'provider_calls': 1, 'tool_calls': []}
            self._update(job_id, telemetry=json.dumps(receipt))
            options['on_wire_request'] = lambda wire: self._update(job_id, telemetry=json.dumps({**receipt, 'wire': wire}))
            options['on_citations'] = lambda refs: self._update(job_id, citations=json.dumps(refs))
            options['on_usage'] = lambda usage: self._update(job_id, usage=json.dumps(_usage(usage)))
            output = ''
            for delta in self.provider.stream(request['model'], request['inputs'], request.get('instructions', ''), event, **options):
                if event.is_set():
                    break
                output += delta
                if len(output.encode('utf-8')) > 2 * 1024 * 1024:
                    raise AccountError('ai_response_capacity_exceeded')
                self._update(job_id, output=output)
            self._update(job_id, status='cancelled' if event.is_set() else 'completed')
        except Exception as exc:
            # Never persist provider payloads, credentials, or arbitrary exception text.
            error = str(exc) if isinstance(exc, AccountError) else 'ai_provider_request_failed'
            from .provider_rejection import safe_rejection
            rejection = safe_rejection(getattr(exc, 'provider_rejection', None))
            if rejection:
                with self.store.db() as db:
                    row = db.execute('SELECT telemetry,output FROM attempts WHERE id=?', (job_id,)).fetchone()
                    telemetry = json.loads(row['telemetry']) if row else {}
                    telemetry['provider_rejection'] = rejection
                    db.execute('UPDATE attempts SET telemetry=? WHERE id=?', (json.dumps(telemetry), job_id))
                    if not event.is_set() and rejection.get('code') == 'subscription_sharing_usage_limit_exceeded':
                        db.execute('INSERT OR REPLACE INTO provider_windows(binding,reset) VALUES (?,?)',
                                   (request['expected_binding'], rejection.get('retry_at')))
                    if (not event.is_set() and rejection.get('before_output') and rejection['http_status'] in (429,503)
                            and not row['output'] and telemetry.get('provider_calls', 1) <= 1 and not telemetry.get('tool_calls')):
                        retries = db.execute('SELECT retries FROM waiting_inputs WHERE id=?',(job_id,)).fetchone()
                        if retries and retries[0] < 2:
                            if rejection.get('code') == 'subscription_sharing_usage_limit_exceeded':
                                # The binding window itself gates dispatch. With no reset only a
                                # successful account verification can wake this admitted request.
                                return time.time()
                            return rejection.get('retry_at') or time.time() + 2 ** (retries[0] + 1)
            self._update(job_id, status='cancelled' if event.is_set() else 'failed', error=error)


def ai_service(ctx, *, existing_only=False):
    from adaos.services.personalization_runtime import current_user_id
    authority = getattr(ctx, 'authority_context', None) or ctx
    state = Path(getattr(authority, 'authority_state_dir', None) or authority.paths.state_dir()).resolve()
    owner_ref = 'user:' + current_user_id(authority)
    key = (str(state), owner_ref)
    root = state / 'ai' / hashlib.sha256(owner_ref.encode()).hexdigest()
    with _LOCK:
        if key not in _SERVICES:
            if existing_only and not (root / 'ai.sqlite3').is_file():
                return None
            from .contracts import install_contracts
            install_contracts(state)
            _SERVICES[key] = AIService(root, owner_ref, bus=getattr(authority, 'bus', None))
        return _SERVICES[key]


def _usage(value):
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in ('input_tokens', 'output_tokens', 'total_tokens')
              if type(value.get(key)) is int and value[key] >= 0}
    for key, field in (('input_tokens_details', 'cached_tokens'), ('output_tokens_details', 'reasoning_tokens')):
        details = value.get(key)
        if isinstance(details, dict) and type(details.get(field)) is int and details[field] >= 0:
            result[key] = {field: details[field]}
    return result
