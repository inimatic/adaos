"""Project MAX responses through the durable Core transport queue."""
from __future__ import annotations
import hashlib
from typing import Any, Mapping
from adaos.services import max_delivery


def text_chunks(text: str, limit: int = 3000) -> list[str]:
    """Bound UTF-16 units as well as Unicode characters accepted by MAX clients."""
    result, part, units = [], [], 0
    for char in str(text or '').strip():
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            result.append(''.join(part))
            part, units = [], 0
        part.append(char)
        units += size
    if part:
        result.append(''.join(part))
    return result


def messages_for(payload: Mapping[str, Any]) -> list[dict]:
    text = str(payload.get('text') or '').strip()
    messages = [{'type': 'text', 'text': part} for part in text_chunks(text)]
    rows = []
    for action in payload.get('actions') or []:
        if not isinstance(action, Mapping) or len(rows) >= 8:
            continue
        label, token = str(action.get('label') or '')[:64], str(action.get('token') or '')
        config = action.get('action') if isinstance(action.get('action'), Mapping) else {}
        params = config.get('params') if isinstance(config.get('params'), Mapping) else {}
        url = str(action.get('url') or (params.get('url') if config.get('type') == 'openUrl' else '') or '')
        if label and url.startswith(('https://', 'http://')) and len(url) <= 2048:
            rows.append([{'text': label, 'url': url}])
        elif label and token and len(token) <= 1024:
            rows.append([{'text': label, 'callback_data': token}])
    if rows and messages:
        messages[0]['keyboard'] = {'inline_keyboard': rows}
    return messages


def dialog_target(meta: Mapping[str, Any]) -> dict:
    return {k: meta.get(k) for k in ('hub_id', 'bot_id', 'chat_id', 'user_id', 'binding_id', 'webspace_id')}


def dialog_operation_key(target: Mapping[str, Any], correlation: str, text: str) -> str:
    digest = hashlib.sha256((correlation + ':' + text).encode()).hexdigest()
    return 'max-dialog:' + hashlib.sha256(str(target).encode()).hexdigest()[:16] + ':' + digest


def project(payload: Mapping[str, Any], meta: Mapping[str, Any], *, connection=None, operation_key: str | None = None,
            source_message_id: str | None = None) -> bool:
    if meta.get('io_type') != 'max' or meta.get('max_delivery_handled') or meta.get('output_delivery_owned'):
        return False
    text = str(payload.get('text') or '').strip()
    if not text or str(payload.get('from') or 'hub') in {'human', 'user'}:
        return False
    target = dialog_target(meta)
    messages = messages_for(payload)
    correlation = str(payload.get('id') or meta.get('request_id') or meta.get('update_id') or '')
    max_delivery.queue(operation_key=operation_key or dialog_operation_key(target, correlation, text),
                       target=target, messages=messages, connection=connection,
                       source_message_id=source_message_id)
    return True
