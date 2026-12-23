"""Immutable, project-scoped design references supplied as text or PNG data."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any
from adaos.sdk.llm.media import image_input
from adaos.services.context_control import ContextControlService

SCHEMA = 'adaos.builder.reference_text.v1'
MAX_FILE_BYTES = 262144
MAX_TOTAL_BYTES = 524288
MAX_REFERENCE_COUNT = 8
MEDIA_TYPES = frozenset({'text/html', 'text/css', 'text/javascript', 'application/javascript',
                         'application/json', 'text/plain', 'text/markdown', 'image/png'})
_PNG_PREFIX = 'data:image/png;base64,'


def _png_data_url(text: str) -> str:
    if not text.startswith(_PNG_PREFIX) or len(text) > MAX_FILE_BYTES:
        raise ValueError('Provide a PNG screenshot as bounded inline data')
    raw = base64.b64decode(text[len(_PNG_PREFIX):], validate=True)
    return image_input(raw, media_type='image/png', detail='high')['data_url']


def model_reference_inputs(artifacts: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Keep text references in the task and send screenshot bytes as image parts."""
    references, parts = [], []
    for artifact in artifacts:
        reference = dict(artifact)
        if reference.get('media_type') == 'image/png':
            data_url = _png_data_url(reference.pop('text'))
            parts.extend([
                {'type': 'input_text', 'text': f"Visual design reference: {reference['name']}"},
                {'type': 'input_image', 'image_url': data_url, 'detail': 'high'},
            ])
        references.append(reference)
    return references, parts


def _project(value):
    if not isinstance(value, str) or not re.fullmatch(r'(scenario|skill|project):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value):
        raise ValueError('A concrete Builder project reference is required')


class _DesignVariants(HTMLParser):
    """Collect declared variant labels without rendering the reference."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.names: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.names.extend(value for key, value in attrs if key == 'data-variant' and value)


class BuilderReferenceArtifacts:
    def __init__(self, *, state_dir=None):
        self.store = ContextControlService(state_dir=state_dir)

    def add(self, *, project_ref: str, name: str, media_type: str, text: str,
            selected_variant: str | None = None, source_reference: Mapping[str, Any] | None = None) -> dict[str, Any]:
        _project(project_ref)
        if (not isinstance(name, str) or not name or len(name) > 160 or name in {'.', '..'}
                or PurePosixPath(name).name != name or '\\' in name or ':' in name
                or any(ord(c) < 32 for c in name)):
            raise ValueError('Reference name must be a plain file name')
        if media_type not in MEDIA_TYPES:
            raise ValueError('Unsupported design reference media type')
        if not isinstance(text, str) or not text or len(text.encode('utf-8')) > MAX_FILE_BYTES:
            raise ValueError('Reference content must be nonempty and within 256 KiB')
        if media_type == 'image/png':
            text = _png_data_url(text)
        selection = {}
        if selected_variant is not None:
            if (media_type != 'text/html' or not isinstance(selected_variant, str) or not selected_variant
                    or len(selected_variant) > 160 or any(ord(char) < 32 for char in selected_variant)):
                raise ValueError('Select a named HTML design variant')
            variants = _DesignVariants()
            variants.feed(text)
            variants.close()
            if variants.names.count(selected_variant) != 1:
                raise ValueError('The selected design variant must identify one declaration in the HTML reference')
            selection['selected_variant'] = selected_variant
        if source_reference is not None:
            if media_type != 'application/json' or selected_variant is not None:
                raise ValueError('A compact design observation must be JSON with its variant supplied by the source')
            if not isinstance(json.loads(text), dict):
                raise ValueError('A compact design observation must be a JSON object')
            original, = self.resolve(project_ref=project_ref, receipts=[source_reference])
            if original['media_type'] != 'text/html' or not original.get('selected_variant'):
                raise ValueError('A compact observation requires one retained HTML design variant')
            selection = {'selected_variant': original['selected_variant'],
                         'source_reference': {key: original['receipt'][key] for key in ('ref', 'digest', 'content_sha256')}}
        value = {'schema': SCHEMA, 'project_ref': project_ref, 'name': name,
                 'media_type': media_type, 'text': text,
                 'content_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
                 'authority': 'reference_only', 'execution': 'never', **selection}
        receipt = self.store.put_artifact(value)
        return {**receipt, 'project_ref': project_ref, 'name': name, 'media_type': media_type,
                'content_sha256': value['content_sha256'], 'content_bytes': len(text.encode('utf-8')), **selection}

    def resolve(self, *, project_ref: str, receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        _project(project_ref)
        if not isinstance(receipts, (list, tuple)) or len(receipts) > MAX_REFERENCE_COUNT:
            raise ValueError('At most eight explicit reference receipts are supported')
        result = []; seen = set(); total = 0
        for receipt in receipts:
            if not isinstance(receipt, Mapping):
                raise ValueError('Invalid reference receipt')
            ref = receipt.get('ref')
            if not isinstance(ref, str) or not ref.startswith('artifact://context/sha256/'):
                raise ValueError('A retained reference receipt is required')
            if receipt.get('digest') != 'sha256:' + ref.rsplit('/', 1)[-1]:
                raise ValueError('Reference receipt identity mismatch')
            value = self.store.get_artifact(ref)
            if not isinstance(value, dict) or value.get('schema') != SCHEMA or value.get('project_ref') != project_ref:
                raise ValueError('Reference belongs to another project or artifact type')
            text = value.get('text')
            if (not isinstance(text, str) or value.get('media_type') not in MEDIA_TYPES
                    or value.get('authority') != 'reference_only' or value.get('execution') != 'never'
                    or value.get('media_type') != receipt.get('media_type')
                    or hashlib.sha256(text.encode('utf-8')).hexdigest() != receipt.get('content_sha256')
                    or value.get('content_sha256') != receipt.get('content_sha256')
                    or value.get('name') != receipt.get('name') or receipt.get('project_ref') != project_ref
                    or value.get('selected_variant') != receipt.get('selected_variant')
                    or value.get('source_reference') != receipt.get('source_reference')
                    or len(text.encode('utf-8')) != receipt.get('content_bytes')
                    or len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                      separators=(',', ':')).encode('utf-8')) != receipt.get('bytes')):
                raise ValueError('Reference content identity mismatch')
            if ref in seen:
                continue
            total += len(text.encode('utf-8'))
            if len(text.encode('utf-8')) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                raise ValueError('Reference context exceeds its explicit byte allowance')
            seen.add(ref)
            result.append({**value, 'receipt': dict(receipt)})
        return result
