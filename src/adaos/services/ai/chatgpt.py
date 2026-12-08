"""Official Sign in with ChatGPT public-client OAuth and streaming Responses."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import padding, rsa

AUTH = 'https://auth.openai.com'
API = 'https://api.openai.com/v1'
SCOPE = 'openid profile email offline_access resource.invoke chatgpt.tokens.use.direct'
PLAN_SCOPE = 'chatgpt.tokens.use.direct'


class AccountError(ValueError):
    def __init__(self, message, *, provider_rejection=None, connection_state=None):
        from .provider_rejection import safe_rejection
        self.provider_rejection = safe_rejection(provider_rejection)
        self.connection_state = connection_state
        super().__init__(message)


def b64decode(value):
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def validate_id_token(token, client_id, nonce, jwks):
    try:
        header64, payload64, signature64 = token.split('.')
        header, payload = json.loads(b64decode(header64)), json.loads(b64decode(payload64))
        if header.get('alg') != 'RS256':
            raise ValueError('algorithm')
        key = next(item for item in jwks['keys'] if item.get('kid') == header.get('kid') and item.get('kty') == 'RSA')
        public = rsa.RSAPublicNumbers(int.from_bytes(b64decode(key['e']), 'big'), int.from_bytes(b64decode(key['n']), 'big')).public_key()
        public.verify(b64decode(signature64), (header64 + '.' + payload64).encode(), padding.PKCS1v15(), hashes.SHA256())
        audience = payload.get('aud')
        if payload.get('iss') != AUTH or client_id not in (audience if isinstance(audience, list) else [audience]):
            raise ValueError('identity')
        if not isinstance(payload.get('exp'), (int, float)) or payload['exp'] <= time.time() - 5:
            raise ValueError('expiry')
        if not isinstance(payload.get('sub'), str) or not payload['sub'] or not hmac.compare_digest(str(payload.get('nonce') or ''), nonce):
            raise ValueError('nonce')
        return payload
    except Exception as exc:
        raise AccountError('Не удалось подтвердить личность аккаунта OpenAI. Повторите подключение.') from exc


class KeyringVault:
    def __init__(self, identity, path, service='AdaOS.AIConnections.key'):
        self.identity = hashlib.sha256(str(identity).encode()).hexdigest()
        self.path = Path(path)
        self.service = service

    def _key(self, create=False):
        import keyring
        key = keyring.get_password(self.service, self.identity)
        if not key and create:
            key = Fernet.generate_key().decode('ascii')
            keyring.set_password(self.service, self.identity, key)
        if not key:
            raise AccountError('Ключ сессии недоступен в хранилище ОС. Подключите аккаунт повторно.',
                               connection_state='session_key_missing')
        return key.encode('ascii')

    def queue_cipher(self):
        # Separate the short-lived request envelopes from the OAuth credential.
        key = hmac.digest(self._key(), b'AdaOS personal inference queue v1', 'sha256')
        return Fernet(base64.urlsafe_b64encode(key))

    def read(self):
        try:
            if not self.path.exists():
                return None
            if self.path.stat().st_size > 256 * 1024:
                raise AccountError('Сохранённая сессия повреждена. Подключите аккаунт повторно.',
                                   connection_state='session_unreadable')
            record = json.loads(Fernet(self._key()).decrypt(self.path.read_bytes()))
            if not isinstance(record, dict):
                raise AccountError('Сохранённая сессия повреждена. Подключите аккаунт повторно.',
                                   connection_state='session_unreadable')
            return record
        except AccountError:
            raise
        except (InvalidToken, ValueError) as exc:
            raise AccountError('Не удалось прочитать сохранённую сессию. Подключите аккаунт ChatGPT повторно.',
                               connection_state='session_unreadable') from exc
        except Exception as exc:
            raise AccountError('Защищённое хранилище ОС недоступно. Проверьте доступ службы AdaOS к хранилищу текущего пользователя и повторите проверку.',
                               connection_state='storage_unavailable') from exc

    def write(self, value):
        staged = self.path.with_name(self.path.name + '.' + secrets.token_hex(8) + '.new')
        try:
            encrypted = Fernet(self._key(create=True)).encrypt(json.dumps(value).encode('utf-8'))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, self.path)
        except Exception as exc:
            raise AccountError('Не удалось сохранить сессию в защищённом хранилище ОС.') from exc
        finally:
            staged.unlink(missing_ok=True)

    def clear(self):
        import keyring
        try:
            self.path.unlink(missing_ok=True)
            if keyring.get_password(self.service, self.identity) is not None:
                keyring.delete_password(self.service, self.identity)
        except Exception as exc:
            raise AccountError('Не удалось удалить сессию из защищённого хранилища ОС.') from exc


class ChatGPTAccount:
    def __init__(self, store, vault=None, http=None, *, agent_name='AdaOS', on_connection_changed=None):
        self.store = store
        self.agent_name = agent_name
        self._on_connection_changed = on_connection_changed
        if not store.setting('host_id'):
            store.set_setting('host_id', 'urn:uuid:' + str(uuid4()))
        # Vault identity survives importing a different OAuth host registration.
        if not store.setting('vault_id'):
            store.set_setting('vault_id', store.setting('host_id'))
        self.vault = vault or KeyringVault('adaos-ai:' + store.setting('vault_id'), store.root/'connection.enc')
        self._http = http
        self._http_lock = threading.Lock()
        self.lock = threading.RLock()
        self.pending = None
        self.error = ''
        self._models = None
        self.probe = {'status': 'idle'}
        self.generation = store.setting('generation', 0)

    @property
    def http(self):
        # Local account/bridge observations do not need a network transport.
        # In particular, do not load TLS stores and proxy transports while
        # starting an unrelated native UI service. Keep normal verified TLS
        # and environment proxy behavior when network access is requested.
        if self._http is None:
            with self._http_lock:
                if self._http is None:
                    self._http = httpx.Client(timeout=httpx.Timeout(45, connect=15), follow_redirects=False)
        return self._http

    @http.setter
    def http(self, value):
        with self._http_lock:
            self._http = value

    def notify_connection_changed(self):
        if self._on_connection_changed is not None:
            try:
                self._on_connection_changed()
            except Exception:
                # The durable result remains readable after an observer disconnects.
                logging.getLogger(__name__).warning('Could not notify ChatGPT connection observers')

    def _active_sign_in(self):
        with self.lock:
            if self.pending is not None and time.monotonic() >= self.pending['deadline']:
                self.pending = None
                self.error = 'Время подключения истекло. Повторите вход.'
                self.notify_connection_changed()
            return self.pending

    def status(self):
        pending = self._active_sign_in()
        error = self.error
        vault_state = None
        try:
            credentials = self.vault.read() or {}
        except AccountError as exc:
            credentials = {}
            if not pending and not error:
                error = str(exc)
            vault_state = exc.connection_state or 'storage_unavailable'
        expired = (credentials.get('expires_at', 0) <= time.time() and not credentials.get('refresh_token')) or self.store.setting('account_reauth') == self._registration(credentials)
        connected = bool(credentials.get('access_token'))
        enabled = connected and PLAN_SCOPE in credentials.get('scope', '').split() and not expired
        if enabled:
            connection_state = 'connected'
        elif pending:
            connection_state = 'connecting'
        elif vault_state:
            connection_state = vault_state
        elif connected:
            connection_state = 'reconnect_required' if expired else 'permission_required'
        else:
            connection_state = 'disconnected'
        proof = self.store.setting('inference_verification', {})
        verified = bool(enabled and proof.get('registration') == self._registration(credentials))
        return {'connected': connected, 'plan_enabled': enabled, 'connection_state': connection_state,
                'binding_ref': self._registration(credentials) if enabled else None,
                'email': credentials.get('email', ''), 'error': error,
                'needs_reauth': connected and expired,
                'generation': self.generation, 'inference_verified': verified,
                'verified_model': proof.get('model', '') if verified else '',
                'verified_at': proof.get('at', '') if verified else '', 'probe': dict(self.probe),
                'pending': bool(pending), 'usage_url': 'https://chatgpt.com/settings/usage'}

    @staticmethod
    def _registration(credentials):
        return hashlib.sha256((credentials.get('subject', '')+'|'+credentials.get('client_id', '')).encode()).hexdigest()

    def binding_ref(self):
        status=self.status()
        if not status['plan_enabled']: raise AccountError('Аккаунт отключён или доступ отозван.')
        return status['binding_ref']

    def _require_reauth(self, registration):
        if self.store.setting('account_reauth') != registration:
            self.store.set_setting('account_reauth', registration)
            self.notify_connection_changed()

    def cancel_sign_in(self):
        with self.lock:
            changed = self.pending is not None or bool(self.error)
            self.pending = None
            self.error = ''
        if changed:
            self.notify_connection_changed()
        return {'ok': True}

    def verify(self):
        """A user-initiated real request; never infer success from sign-in alone."""
        with self.lock:
            if self.probe['status'] == 'running':
                return {'ok': True}
            if not self.status()['plan_enabled']:
                raise AccountError('Сначала подключите личный аккаунт ChatGPT.')
            generation = self.generation
            self.probe = {'status': 'running'}
        self.notify_connection_changed()

        def work():
            try:
                models = self.models(refresh=True)
                if not models:
                    raise AccountError('Аккаунт не вернул доступных моделей.')
                text = ''.join(self.stream(models[0]['id'], [{'role': 'user', 'content': 'Reply with exactly OK.'}], '', threading.Event()))
                if not text.strip():
                    raise AccountError('Модель завершила запрос без текстового ответа.')
                result = {'status': 'completed'}
            except Exception as exc:
                result = {'status': 'failed', 'error': str(exc) if isinstance(exc, AccountError) else 'Проверка не завершилась. Повторите попытку.'}
            with self.lock:
                if generation != self.generation:
                    return
                self.probe = result
                if result['status'] == 'completed':
                    self.store.clear_provider_window(self.binding_ref())
            self.notify_connection_changed()
        threading.Thread(target=work, daemon=True, name='context-chat-account-check').start()
        return {'ok': True}

    def start(self):
        with self.lock:
            active = self._active_sign_in()
            if active is not None:
                return {'url': active['authorization_url']}
            state, nonce, verifier = (secrets.token_urlsafe(40) for _ in range(3))
            account = self

            class Callback(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_GET(self):
                    parsed = urlsplit(self.path)
                    query = parse_qs(parsed.query)
                    if parsed.path != '/auth/callback' or not hmac.compare_digest(query.get('state', [''])[0], state):
                        self.send_response(400)
                        self.send_header('Content-Length', '0')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        self.close_connection = True
                        return
                    error = ''
                    try:
                        account._complete(query, pending)
                        message = 'Аккаунт подключён. Можно вернуться в AdaOS.'
                    except Exception as exc:
                        error = str(exc) if isinstance(exc, AccountError) else 'Не удалось завершить подключение. Повторите вход.'
                        message = error
                    finally:
                        with account.lock:
                            if account.pending is pending:
                                account.pending = None
                                account.error = error
                                account.notify_connection_changed()
                    body = ('<!doctype html><meta charset="utf-8"><title>AdaOS</title><p>' + html.escape(message) + '</p>').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Referrer-Policy', 'no-referrer')
                    self.end_headers()
                    self.wfile.write(body)

            server = HTTPServer(('127.0.0.1', 0), Callback)
            server.timeout = 1
            pending = {'state': state, 'nonce': nonce, 'verifier': verifier,
                       'redirect_uri': f'http://127.0.0.1:{server.server_port}/auth/callback',
                       'client_id': self.store.setting('client_id') or 'dynamic_agent_client', 'deadline': time.monotonic() + 300}
            params = {'client_id': pending['client_id'], 'ext_agent_host_id': self.store.setting('host_id'),
                      'response_type': 'code', 'redirect_uri': pending['redirect_uri'], 'scope': SCOPE,
                      'resource': API, 'state': state, 'nonce': nonce, 'code_challenge_method': 'S256',
                      'code_challenge': base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')}
            if pending['client_id'] == 'dynamic_agent_client':
                params['agent_name_hint'] = self.agent_name
            # This URL crosses the SDK/UI boundary. Reauthorization without an
            # ID-token hint is supported; keep every retained token in Core.
            # The issued client id and validated subject still pin the account.
            pending['authorization_url'] = AUTH + '/api/accounts/authorize?' + urlencode(params)
            self.pending, self.error = pending, ''

            def listen():
                try:
                    while self._active_sign_in() is pending:
                        server.handle_request()
                finally:
                    server.server_close()
                    with self.lock:
                        if self.pending is pending:
                            self.pending = None
                            self.error = 'Время подключения истекло. Повторите вход.'
                            self.notify_connection_changed()

            threading.Thread(target=listen, daemon=True, name='context-chat-oauth').start()
            self.notify_connection_changed()
            return {'url': pending['authorization_url']}

    def _complete(self, query, pending):
        if self._active_sign_in() is not pending:
            raise AccountError('Попытка подключения истекла.')
        if query.get('error'):
            raise AccountError('Разрешение на подключение не выдано. Можно попробовать снова.')
        client_id = query.get('client_id', [pending['client_id']])[0]
        if pending['client_id'] == 'dynamic_agent_client':
            if not client_id or client_id == 'dynamic_agent_client':
                raise AccountError('OpenAI не вернул идентификатор регистрации.')
        elif client_id != pending['client_id']:
            raise AccountError('Регистрация аккаунта не совпала. Подключение отклонено.')
        code = query.get('code', [''])[0]
        if not code:
            raise AccountError('OpenAI не вернул код авторизации.')
        data = self._token({'grant_type': 'authorization_code', 'client_id': client_id, 'code': code,
                            'code_verifier': pending['verifier'], 'redirect_uri': pending['redirect_uri'], 'resource': API})
        jwks = self.http.get(AUTH + '/.well-known/jwks.json')
        jwks.raise_for_status()
        identity = validate_id_token(data.get('id_token', ''), client_id, pending['nonce'], jwks.json())
        prior = self.store.setting('subject')
        if prior and prior != identity['sub']:
            raise AccountError('Эта регистрация привязана к другому аккаунту. Сначала отключите текущий аккаунт.')
        data.update(client_id=client_id, subject=identity['sub'], email=identity.get('email', ''), expires_at=time.time()+int(data.get('expires_in', 3600)))
        with self.lock:
            if self._active_sign_in() is not pending:
                raise AccountError('Подключение отменено.')
            if pending['client_id'] == 'dynamic_agent_client':
                self.store.set_setting('client_id', client_id)
            if PLAN_SCOPE not in data.get('scope', '').split() or not data.get('access_token'):
                raise AccountError('Не выдано разрешение использовать план ChatGPT. Подключите подходящий Plus/Pro аккаунт и разрешите расход плана.')
            self.vault.write(data)
            self.store.set_setting('subject', identity['sub'])
            self._models = None
            self.generation += 1
            self.store.set_setting('generation', self.generation)
            self.probe = {'status': 'idle'}
            self.store.set_setting('account_reauth', None)

    def _token(self, data):
        try:
            response = self.http.post(AUTH + '/api/accounts/oauth/token', data=data)
            if response.status_code != 200:
                if data.get('grant_type') == 'refresh_token' and response.status_code in (400, 401):
                    self._require_reauth(self._registration(self.vault.read() or {}))
                raise AccountError('Сессия OpenAI не обновилась. Подключите аккаунт повторно.')
            result = response.json()
            if not isinstance(result, dict):
                raise AccountError('Некорректный ответ авторизации OpenAI.')
            return result
        except httpx.HTTPError as exc:
            raise AccountError('Не удалось связаться с сервером авторизации OpenAI.') from exc

    def access_token(self):
        with self.lock:
            data = self.vault.read() or {}
            if not data.get('access_token') or PLAN_SCOPE not in data.get('scope', '').split():
                raise AccountError('Подключите личный аккаунт ChatGPT и разрешите использование плана.')
            if data.get('expires_at', 0) <= time.time()+45:
                if not data.get('refresh_token'):
                    raise AccountError('Сессия истекла. Подключите аккаунт повторно.')
                renewed = self._token({'grant_type': 'refresh_token', 'client_id': data['client_id'], 'refresh_token': data['refresh_token'], 'resource': API})
                data.update(renewed)
                data['expires_at'] = time.time()+int(renewed.get('expires_in', 3600))
                if PLAN_SCOPE not in data.get('scope', '').split():
                    self.vault.clear()
                    self.notify_connection_changed()
                    raise AccountError('Разрешение использовать план отозвано. Подключите аккаунт повторно.')
                self.vault.write(data)
            return data['access_token']

    def disconnect(self):
        warning = ''
        with self.lock:
            data = self.vault.read() or {}
            if data.get('refresh_token'):
                try:
                    discovery = self.http.get(AUTH+'/.well-known/openid-configuration')
                    discovery.raise_for_status()
                    endpoint = discovery.json().get('revocation_endpoint', '')
                    if not endpoint.startswith(AUTH+'/'):
                        raise ValueError('revocation endpoint')
                    response = self.http.post(endpoint, data={'token': data['refresh_token'], 'token_type_hint': 'refresh_token', 'client_id': data['client_id']})
                    response.raise_for_status()
                except Exception:
                    warning = 'Локальная сессия удалена. Отзыв на стороне OpenAI не подтверждён; отключите приложение в настройках ChatGPT.'
            self.vault.clear()
            self.pending = None
            self._models = None
            self.generation += 1
            self.store.set_setting('generation', self.generation)
            self.probe = {'status': 'idle'}
            self.store.set_setting('inference_verification', {})
            self.store.set_setting('client_id', None)
            self.store.set_setting('subject', None)
            self.store.set_setting('account_reauth', None)
            self.error = warning
        self.notify_connection_changed()
        return self.status()

    def models(self, refresh=False):
        with self.lock:
            token = self.access_token()
            registration = self._registration(self.vault.read() or {})
            session = (self.generation, registration)
            if (not refresh and self._models and self._models[0] == session
                    and time.monotonic() - self._models[1] < 90):
                return self._models[2]
        try:
            response = self.http.get(API+'/models', headers={'Authorization': 'Bearer '+token})
            if response.status_code == 401:
                with self.lock:
                    self._check_catalog_session(session, token)
                    self._require_reauth(registration)
                    self._models = None
                raise AccountError('Сессия OpenAI истекла или отозвана. Подключите аккаунт повторно.')
            response.raise_for_status()
            payload = response.json()
            rows = payload.get('models', payload.get('data', []))
            from .models import descriptor
            models = [descriptor(row) for row in rows if isinstance(row,dict) and row.get('visibility','list')=='list' and (row.get('slug') or row.get('id'))]
            from .provider_rejection import safe_rejection
            for model in models:
                rejection=self.store.setting('model_rejection:'+str(model['id']))
                # Availability belongs to the current provider catalogue. A
                # failed schema/tool/effort request is not a model-wide ban.
                # Preserve attributed diagnostics separately; old unattributed
                # observations remain in the Store, not an inferred denial.
                if isinstance(rejection, dict) and rejection.get('registration') == registration:
                    evidence = safe_rejection(rejection)
                    if evidence:
                        model['last_request_rejection'] = evidence
            with self.lock:
                self._check_catalog_session(session, token)
                self._models = (session, time.monotonic(), models)
            return models
        except httpx.HTTPError as exc:
            raise AccountError('Не удалось получить доступные модели. Проверьте подключение аккаунта.') from exc

    def _check_catalog_session(self, session, token):
        credentials = self.vault.read() or {}
        if (session != (self.generation, self._registration(credentials))
                or token != credentials.get('access_token')):
            raise AccountError('Аккаунт ChatGPT изменился. Обновите список моделей.')

    def stream(self, model, inputs, instructions, cancelled, web_search=False, on_citations=None, reasoning_effort=None, expected_binding=None, text=None, on_usage=None, tools=None, tool_choice=None, on_output_items=None, on_wire_request=None):
        with self.lock:
            if cancelled.is_set():
                return
            if expected_binding is not None and self.binding_ref()!=expected_binding:
                raise AccountError('Аккаунт изменился после отправки. Запрос остановлен.')
            token = self.access_token()
            generation = self.generation
            registration = self._registration(self.vault.read() or {})
        completed = False
        text_received = False
        function_calls_received = False
        finished_items = {}
        payload = {'model': model, 'input': inputs, 'instructions': instructions, 'store': False, 'stream': True}
        if text is not None:
            payload['text'] = text
        if reasoning_effort is not None:
            payload['reasoning']={'effort':reasoning_effort}
        if web_search:
            payload['tools'] = [{'type': 'web_search'}]
        if tools:
            if web_search or not callable(on_output_items):
                raise AccountError('ai_tool_response_observer_required')
            payload['tools'] = tools
            payload['tool_choice'] = tool_choice or 'auto'
            payload['include'] = ['reasoning.encrypted_content']
        # Pin exactly the bytes sent, including schema property order. A
        # sorted-object digest is useful for semantic identity but is not an
        # observation of the transmitted JSON or its ordered grammar.
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
        try:
            if cancelled.is_set():
                return
            if on_wire_request:
                on_wire_request({'model': model, 'store': payload['store'], 'stream': payload['stream'],
                    'reasoning_effort':payload.get('reasoning',{}).get('effort'),
                    'tool_types': [item['type'] for item in payload.get('tools', [])],
                    'input_items': len(inputs),
                    'body_sha256': hashlib.sha256(body).hexdigest(),
                    'body_digest_basis': 'serialized_utf8',
                    'text_format': (text or {}).get('format', {}).get('type'),
                    'output_schema_digest': 'sha256:' + hashlib.sha256(json.dumps(
                        text['format']['schema'], sort_keys=True, ensure_ascii=False, separators=(',', ':')
                    ).encode('utf-8')).hexdigest() if isinstance((text or {}).get('format', {}).get('schema'), dict) else None,
                    'schema_name': (text or {}).get('format', {}).get('name')})
            with self.http.stream('POST', API+'/responses', headers={'Authorization': 'Bearer '+token, 'Content-Type': 'application/json'},
                                  content=body,
                                  timeout=httpx.Timeout(45, connect=15, read=600)) as response:
                if response.status_code != 200:
                    from .provider_rejection import response_rejection
                    rejection = response_rejection(response, web_search=web_search,
                        output_schema=(text or {}).get('format', {}).get('schema'))
                    if response.status_code in (429, 503):
                        from .provider_rejection import retry_at
                        rejection['before_output'] = True
                        deadline = retry_at(response.headers.get('Retry-After'))
                        if deadline is not None:
                            rejection['retry_at'] = deadline
                    self.store.set_setting('model_rejection:'+model,{**rejection,'observed_at':time.time(),
                        'registration':registration,'effort':reasoning_effort,'web_search':web_search,'reason':'provider_rejected_request'})
                    if response.status_code == 401:
                        with self.lock:
                            if self.generation == generation:
                                self._require_reauth(registration)
                        raise AccountError('Сессия OpenAI истекла или отозвана. Подключите аккаунт повторно.', provider_rejection=rejection)
                    if response.status_code == 429:
                        raise AccountError('Доступные ресурсы плана исчерпаны или временно ограничены. Проверьте расход в ChatGPT и повторите позже.', provider_rejection=rejection)
                    if web_search and rejection['kind'] == 'tools':
                        raise AccountError('OpenAI отклонил запрос с веб-поиском. Инструмент может быть недоступен для этой модели или аккаунта. Выберите другую модель или выключите поиск в меню «+».', provider_rejection=rejection)
                    if rejection['kind'] == 'reasoning':
                        raise AccountError('Провайдер отклонил выбранную силу reasoning. Обновите модели или выберите «По умолчанию». Повтор автоматически не выполняется.', provider_rejection=rejection)
                    hint = {'schema': 'Контракт структурированного ответа отклонён; требуется проверка схемы в Core.',
                            'account_scope': 'У аккаунта нет требуемого разрешения.',
                            'access': 'Доступ к операции отклонён; причина reasoning не подтверждена.',
                            'model': 'Проверьте доступность выбранной модели.'}.get(rejection['kind'],
                            'Причина не определена; сохранены безопасные код и параметр ошибки.')
                    raise AccountError(f'OpenAI отклонил запрос (HTTP {response.status_code}). {hint} Автоматического повтора нет.', provider_rejection=rejection)
                for line in response.iter_lines():
                    if cancelled.is_set():
                        return
                    if generation!=self.generation:
                        raise AccountError('Аккаунт изменился во время запроса. Ответ остановлен.')
                    if not line.startswith('data:'):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == '[DONE]':
                        continue
                    event = json.loads(raw)
                    if event.get('type') == 'response.output_text.delta':
                        text_received = text_received or bool(str(event.get('delta') or '').strip())
                        yield str(event.get('delta') or '')
                    elif event.get('type') == 'response.output_item.done' and tools:
                        index, item = event.get('output_index'), event.get('item')
                        if (type(index) is not int or not 0 <= index < 64 or not isinstance(item, dict)
                                or len(json.dumps(item).encode('utf-8')) > 512 * 1024
                                or index in finished_items and finished_items[index] != item):
                            raise AccountError('ai_tool_response_invalid')
                        finished_items[index] = item
                    elif event.get('type') == 'response.completed':
                        items = (event.get('response') or {}).get('output') or []
                        # Some streaming gateways omit output from the lifecycle
                        # envelope. Only completed items may fill that omission;
                        # added/argument-delta events never authorize execution.
                        if tools and finished_items:
                            if (not isinstance(items, list) or items and any(
                                    index >= len(items) or items[index] != item
                                    for index, item in finished_items.items())):
                                raise AccountError('ai_tool_response_invalid')
                            if not items:
                                if sorted(finished_items) != list(range(len(finished_items))):
                                    raise AccountError('ai_tool_response_invalid')
                                items = [finished_items[index] for index in sorted(finished_items)]
                        function_calls_received = bool(tools and any(item.get('type') == 'function_call' for item in items))
                        if on_output_items:
                            on_output_items(items)
                        if on_usage:
                            on_usage((event.get('response') or {}).get('usage') or {})
                        if on_citations:
                            citations, offset = [], 0
                            for item in (event.get('response') or {}).get('output', []):
                                if item.get('type') != 'message':
                                    continue
                                for part in item.get('content', []):
                                    if part.get('type') != 'output_text':
                                        continue
                                    for annotation in part.get('annotations', []):
                                        url = annotation.get('url', '')
                                        parsed = urlsplit(url)
                                        start, end = annotation.get('start_index'), annotation.get('end_index')
                                        if annotation.get('type') == 'url_citation' and parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username and type(start) is int and type(end) is int and 0 <= start < end <= len(part.get('text', '')):
                                            citations.append({'url': url, 'title': str(annotation.get('title') or parsed.hostname)[:400], 'start_index': offset + start, 'end_index': offset + end})
                                    offset += len(part.get('text', ''))
                            on_citations(citations[:100])
                        completed = True
                        break
                    elif event.get('type') in ('response.failed', 'response.incomplete', 'error'):
                        error = (event.get('response') or {}).get('error') or event.get('error') or {}
                        code = str(error.get('code') or 'request_failed')
                        if code == 'subscription_sharing_usage_limit_exceeded':
                            raise AccountError('Достигнут лимит личного плана. Откройте управление расходом в ChatGPT.',
                                provider_rejection={'kind': 'quota', 'code': code, 'http_status': response.status_code})
                        if code == 'subscription_sharing_usage_unavailable':
                            raise AccountError('Ресурс личного плана сейчас недоступен. Повторите запрос позже.',
                                provider_rejection={'kind': 'provider_unavailable', 'code': code, 'http_status': response.status_code})
                        if web_search and code in ('unsupported_tool', 'invalid_tool', 'tool_not_supported', 'invalid_request_error'):
                            raise AccountError('Веб-поиск недоступен для этой модели или аккаунта. Выберите другую модель или выключите поиск в меню «+».')
                        raise AccountError('Запрос OpenAI не завершён. Попробуйте повторить его.')
        except httpx.HTTPError as exc:
            raise AccountError('Соединение с OpenAI прервалось. Можно повторить запрос.') from exc
        if not completed and not cancelled.is_set():
            raise AccountError('Ответ прервался до подтверждения завершения. Можно повторить запрос.')
        if completed and not cancelled.is_set():
            if not text_received and not function_calls_received:
                raise AccountError('Модель завершила запрос без текстового ответа. Выберите текстовую модель и повторите.')
            with self.lock:
                if generation == self.generation:
                    was_verified = self.store.setting('inference_verification', {}).get('registration') == registration
                    self.store.set_setting('inference_verification', {'registration': registration, 'model': model, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})
                    if not was_verified and self.probe['status'] != 'running':
                        self.notify_connection_changed()
