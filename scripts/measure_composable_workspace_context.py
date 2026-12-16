"""Measure the native workspace input and compiler without submitting inference.

Use the exact registry Builder source, an isolated managed task state directory,
and the two retained same-design references. Compare mixed versus explicitly
surface-only reviewed Briefs. Fixture interpretation is not provider evidence.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from adaos.e2e.composable_workspace_conformance import (  # noqa: E402
    native_reference_candidate, native_workspace_generation_inputs,
)
from adaos.e2e.prototype_context_ablation import native_builder  # noqa: E402
from adaos.sdk.llm.llm_client import _llm_root_payload  # noqa: E402
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate  # noqa: E402
from adaos.services.builder_context import canonical, digest, estimate_tokens  # noqa: E402
from adaos.services.builder_intent import capture_intent, compile_prototype_brief  # noqa: E402
from adaos.services.context_control import ContextControlService  # noqa: E402
from adaos.services.contract_context_admission import (  # noqa: E402
    admit_contract_input, workspace_generation_scope,
)


def size(value):
    return len(canonical(value).encode('utf-8'))


def measure(brief, candidate, *, name, profile, state_dir, native, repetitions):
    start = time.perf_counter()
    prepared, messages, text, submitted = native_workspace_generation_inputs(
        brief, journal_dir=state_dir / 'generation', native_builder=native)
    prepare_seconds = time.perf_counter() - start
    plan = prepared['generation_plan']
    service = ContextControlService(state_dir / 'context')
    with patch('adaos.services.context_control.ContextControlService', return_value=service):
        start = time.perf_counter()
        payload, _ = _llm_root_payload(messages, model=next(stage['model'] for stage in plan['stages'] if stage['name'] == 'generation'), text=text,
            request_id=f'cw-measure-{name}-{profile}', generation_plan=plan)
        adapter_seconds = time.perf_counter() - start
    scope = workspace_generation_scope(messages, plan)
    receipt = admit_contract_input(payload, snapshot=scope['snapshot'], required_ids=scope['required_ids'])
    if receipt['tool_scope'] or receipt['binding_availability'] != 'not_assessed':
        raise RuntimeError('Prototype measurement unexpectedly admitted owner authority')
    packet = next(json.loads(part)['platform_contracts'] for part in payload['instructions'].split('\n\n')
        if part.startswith('{"platform_contracts":'))
    context_bytes = {key: size(payload[key]) for key in ('instructions', 'input', 'text')}
    context_text = canonical({key: payload[key] for key in ('instructions', 'input', 'text')})
    projected = native_reference_candidate(candidate, prepared)
    durations = []
    results = []
    for _ in range(repetitions):
        start = time.perf_counter()
        results.append(compile_semantic_prototype_candidate(projected, brief=prepared['prototype_brief'],
            project_ref=f'fixture:cw-{name}'))
        durations.append(round(time.perf_counter() - start, 6))
    result = results[0]
    if any(row['semantic_document'] != result['semantic_document'] or row['webui'] != result['webui'] for row in results):
        raise RuntimeError('Reference compiler is not deterministic')
    page = result['webui']['ui']['application']['desktop']['pageSchema']
    render_projection = {key: page.get(key) for key in ('layout', 'widgets', 'initialState')}
    return {'reference': name, 'profile': profile, 'scope': 'native source prompt assembly and final adapter; retained fixture interpretation/candidate; no inference',
        'brief_digest': prepared['prototype_brief']['digest'], 'plan_digest': plan['digest'],
        'input_digest': receipt['input_digest'], 'contract_receipt_digest': receipt['receipt_digest'],
        'context_fields_utf8_bytes': context_bytes, 'total_context_utf8_bytes': len(context_text.encode('utf-8')),
        'estimated_context_tokens_utf8_div4': estimate_tokens(context_text),
        'provider_schema_bytes': size(text['format']['schema']), 'provider_schema_defs': len(text['format']['schema']['$defs']),
        'platform_packet_bytes': size(packet), 'closure': receipt['required_closure'],
        'model_calls': 0, 'fixture_interpretation_submissions': submitted, 'provider_usage': None,
        'preparation_seconds': round(prepare_seconds, 6), 'adapter_seconds': round(adapter_seconds, 6),
        'candidate_bytes': size(projected), 'canonical_bytes': size(result['semantic_document']),
        'webui_bytes': size(result['webui']), 'compile_seconds': durations,
        'compile_median_seconds': statistics.median(durations),
        'semantic_digest': result['semantic_digest'], 'webui_digest': digest(result['webui']),
        'render_projection_digest': digest(render_projection),
        'fixture_surface_checks': len(result['representative_surface_checks'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry-root', required=True, type=Path)
    parser.add_argument('--state-dir', required=True, type=Path, help='New isolated managed task state directory')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--repetitions', default=3, type=int, choices=range(1, 11))
    args = parser.parse_args()
    if args.state_dir.exists():
        raise SystemExit('Use a new isolated run directory; retained evidence is never overwritten')
    args.state_dir.mkdir(parents=True)
    source = args.registry_root / 'skills/builder_skill/handlers/main.py'
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    rows = []
    fixtures = ROOT / 'tests/fixtures/composable_workspaces'
    # No discovery transport, external provider connection, or runtime state.
    with patch.dict(os.environ, {'ADAOS_BUILDER_PROTOTYPE_MCP_ENABLED': '0'}):
        native = native_builder(source)
        for name in ('builder', 'pm'):
            brief = json.loads((fixtures / f'{name}.brief.json').read_text(encoding='utf-8'))
            candidate = json.loads((fixtures / f'{name}.candidate.json').read_text(encoding='utf-8'))
            mixed_context = copy.deepcopy(brief['interface_context'])
            mixed_context.pop('functional_only')
            mixed = compile_prototype_brief(capture_intent(brief['problem']['value']), interface_context=mixed_context)
            for profile, value in (('mixed', mixed), ('functional_only', brief)):
                row = measure(value, candidate, name=name, profile=profile,
                    state_dir=args.state_dir / name / profile, native=native, repetitions=args.repetitions)
                rows.append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
    for name in ('builder', 'pm'):
        matching = [row for row in rows if row['reference'] == name]
        if len({row['render_projection_digest'] for row in matching}) != 1:
            raise RuntimeError('Context compactness changed the actual layout/widget/initial state realization')
    result = {'schema': 'adaos.e2e.workspace_context_measurement.v1', 'registry_source_sha256': source_digest,
              'model_calls': 0, 'provider_usage': None, 'rows': rows}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
