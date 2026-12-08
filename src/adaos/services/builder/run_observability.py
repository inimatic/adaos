"""Bounded, source-attributed execution measurements and Builder projections."""
from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError


@lru_cache(maxsize=1)
def _validator():
    schema = json.loads((Path(__file__).resolve().parents[2] / 'abi/builder.run.v1.schema.json').read_text(encoding='utf-8'))
    return Draft202012Validator({'$ref': '#/$defs/execution_metrics', '$defs': schema['$defs']})


def validate_execution_metrics(value):
    if value is None:
        return None
    _validator().validate(value)
    if any(isinstance(item, float) and not math.isfinite(item) for item in value.values()):
        raise ValidationError('execution measurements must be finite')
    if value.get('cost_basis') == 'zero_model' and (value.get('source') != 'core.semantic_graph'
            or value.get('llm_calls') != 0 or value.get('cost_usd') != 0 or value.get('provider_calls', 0) != 0):
        raise ValidationError('zero_model requires explicit zero-call Core evidence')
    if value.get('provider_calls_complete') and 'provider_calls' not in value:
        raise ValidationError('complete provider accounting requires an observed total')
    for total, subset in (('input_tokens', 'cached_input_tokens'), ('output_tokens', 'reasoning_tokens')):
        if total in value and subset in value and value[subset] > value[total]:
            raise ValidationError(f'{subset} exceeds its containing {total}')
    return copy.deepcopy(dict(value))


def execution_metrics_from_llm(result: Mapping, *, reasoning_effort=None):
    mapping = lambda value: value if isinstance(value, Mapping) else {}
    telemetry = mapping(result.get('telemetry'))
    usage = mapping(telemetry.get('usage')) or mapping(result.get('usage'))
    provider = mapping(telemetry.get('provider'))
    metrics = {'source': 'builder.llm_result'}
    model = result.get('model') or provider.get('model')
    if model:
        metrics['model'] = str(model)
    if provider.get('model') and provider['model'] != model:
        metrics['resolved_model'] = str(provider['model'])
    if reasoning_effort:
        metrics['reasoning_effort'] = str(reasoning_effort)
    for name in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens'):
        value = usage.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            metrics[name] = value
    repair = mapping(telemetry.get('repair'))
    known_jobs = {}
    provider_counts = {}
    pending = [telemetry, repair]
    seen = set()
    while pending:
        source = pending.pop(0)
        if id(source) in seen:
            continue
        seen.add(id(source))
        if source.get('root_job_id'):
            identity = str(source['root_job_id'])
            known_jobs[identity] = None
            count = source.get('provider_calls')
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                provider_counts.setdefault(identity, set()).add(count)
        history = source.get('history')
        if isinstance(history, list):
            pending.extend(row for row in history if isinstance(row, Mapping))
        if len(known_jobs) > 16 or len(seen) > 64:
            raise ValidationError('Builder attempt identities exceed the retained run bound')
    observed_attempts = telemetry.get('attempt_observations')
    if isinstance(observed_attempts, list) and observed_attempts:
        # Native Builder records disjoint receipts before presenting its legacy
        # aggregate. Never add that aggregate to its own constituent attempts.
        # Identity comes from every retained source, not just the receipts that
        # happened to arrive first. The legacy usage can be an aggregate and
        # must not be assigned to any of these missing constituent receipts.
        unique = {identity: {'root_job_id': identity} for identity in known_jobs}
        def merge_facts(before, after):
            merged = copy.deepcopy(before)
            for key, value in after.items():
                if key not in merged:
                    merged[key] = copy.deepcopy(value)
                elif isinstance(merged[key], Mapping) and isinstance(value, Mapping):
                    merged[key] = merge_facts(merged[key], value)
                elif merged[key] != value or type(merged[key]) is not type(value):
                    raise ValueError('conflicting attempt facts')
            return merged
        for row in observed_attempts:
            if not isinstance(row, Mapping) or not row.get('root_job_id'):
                continue
            identity = str(row['root_job_id'])
            if identity not in unique:
                unique[identity] = dict(row)
            else:
                try:
                    if unique[identity].get('conflict'):
                        raise ValueError('unreconciled conflict')
                    unique[identity] = merge_facts(unique[identity], dict(row))
                except ValueError:
                    unique[identity] = {'root_job_id': identity, 'conflict': True}
        if unique:
            if len(unique) > 16:
                raise ValidationError('Builder attempt observations exceed the retained run bound')
            metrics['llm_calls'] = len(unique)
            metrics['repair_attempts'] = max(0, len(unique) - 1)
            metrics['source_refs'] = [f'llm_job:{identity}' for identity in unique]
            attempts = []
            for identity, row in unique.items():
                single = execution_metrics_from_llm({'telemetry': {
                    key: value for key, value in row.items()
                    if key in {'root_job_id', 'usage', 'cost', 'provider', 'timing', 'provider_calls'}}, 'model': row.get('model')})
                attempts.append({'job_id': identity, 'status': 'conflict' if row.get('conflict') else 'observed',
                    **{key: single[key] for key in ('model', 'input_tokens', 'cached_input_tokens', 'output_tokens',
                        'reasoning_tokens', 'cost_usd', 'cost_basis', 'root_execution_ms', 'root_queue_ms', 'provider_calls') if key in single}})
            # Only a complete set may be presented as the total. Retain known
            # subtotals in attempts, where unknown receipts stay visible.
            for key in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens', 'root_execution_ms', 'root_queue_ms'):
                metrics.pop(key, None)
                if all(key in row for row in attempts):
                    metrics[key] = sum(row[key] for row in attempts)
            if all('cost_usd' in row for row in attempts) and len({row['cost_basis'] for row in attempts}) == 1:
                metrics.update(cost_usd=sum(row['cost_usd'] for row in attempts), cost_basis=attempts[0]['cost_basis'])
            metrics['attempt_observations'] = attempts
            metrics['usage_complete'] = all({'input_tokens', 'output_tokens'} <= row.keys() for row in attempts)
            metrics['provider_calls_complete'] = all('provider_calls' in row and row['status'] != 'conflict' for row in attempts)
            if metrics['provider_calls_complete']:
                metrics['provider_calls'] = sum(row['provider_calls'] for row in attempts)
            return validate_execution_metrics(metrics)
    jobs = list(known_jobs)
    if jobs:
        metrics['llm_calls'] = len(jobs)
        metrics['repair_attempts'] = max(0, len(jobs) - 1)
        metrics['source_refs'] = [f'llm_job:{item}' for item in jobs]
        metrics['usage_complete'] = len(jobs) == 1 and {'input_tokens', 'output_tokens'} <= usage.keys()
        metrics['provider_calls_complete'] = all(len(provider_counts.get(identity, ())) == 1 for identity in jobs)
        if metrics['provider_calls_complete']:
            metrics['provider_calls'] = sum(next(iter(provider_counts[identity])) for identity in jobs)
    timing = mapping(telemetry.get('timing'))
    for target, value in [('root_execution_ms', timing.get('execution_ms')), ('root_queue_ms', timing.get('queue_ms')),
                          ('client_wait_ms', telemetry.get('wait_elapsed_ms'))]:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            metrics[target] = value
    def measured_cost(cost):
        cost = mapping(cost)
        # Cost must have an explicit basis. Missing metering is never $0.
        basis = cost.get('basis') or ('estimate' if 'estimated_usd' in cost else None)
        usd = cost.get('estimated_usd') if basis == 'estimate' else cost.get('usd')
        if basis in {'estimate', 'metered', 'invoiced'} and isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd >= 0:
            return usd, basis
        return None
    cost = measured_cost(telemetry.get('cost') or result.get('cost'))
    if repair and repair.get('root_job_id') != telemetry.get('root_job_id'):
        repair_cost = measured_cost(repair.get('cost'))
        # A known primary charge is not the total cost of a partially metered repair.
        cost = (cost[0] + repair_cost[0], cost[1]) if cost and repair_cost and cost[1] == repair_cost[1] else None
    if len(jobs) > 2:
        cost = None
    if cost:
        metrics.update(cost_usd=cost[0], cost_basis=cost[1])
    return validate_execution_metrics(metrics)


def prototype_run_summaries(change):
    """Show up to four current Change runs, preferring in-flight prototype work."""
    active, terminal = [], []
    for run in reversed((change or {}).get("runs") or []):
        activity = run["activity"]
        if not (activity.startswith(("prototype_generation_", "prototype_interpretation_", "prototype_semantic_model_"))
                or activity == "prototype_revision_recorded"):
            continue
        group = active if run["status"] in {"queued", "running"} else terminal
        if len(group) < 4:
            row = {key: run[key] for key in ("run_id", "activity", "status", "started_at", "completed_at") if run.get(key)}
            revision = next((ref.removeprefix("ui_revision:") for ref in run.get("output_refs") or [] if ref.startswith("ui_revision:")), None)
            if revision:
                row["revision"] = revision
            group.append(row)
        if len(active) == 4:
            break
    return (active + terminal)[:4]


def project_run(value: Mapping, *, request=None, source_message_ids=()):
    row = copy.deepcopy(dict(value))
    activity = str(row.get('activity') or 'workflow')
    identity = str(row.get('run_id') or row.get('id') or '')
    revision = next((str(ref).removeprefix('ui_revision:') for ref in row.get('output_refs') or []
                     if str(ref).startswith('ui_revision:')), None)
    metrics = row.get('execution_metrics') or {}
    no_llm = metrics.get('llm_calls') == 0
    row.update(id=identity, title=' · '.join(filter(None, [activity, f'UI {revision}' if revision else None, identity[-32:]])),
               stage='prototype' if activity.startswith('prototype_') else activity,
               revision=revision, request=request, source_message_ids=list(source_message_ids),
               model_label='Core (no LLM)' if no_llm else (' → '.join(filter(None, [metrics.get('model'), metrics.get('resolved_model')])) or '—'),
               effort_label=metrics.get('reasoning_effort') or '—',
               pipeline_stage_label=metrics.get('pipeline_stage') or '—',
               cost_label=(f"${metrics['cost_usd']:.8g} ({metrics['cost_basis']})" if 'cost_usd' in metrics else '—'),
               root_time_label=(f"{metrics['root_execution_ms']:g} ms" if 'root_execution_ms' in metrics else '—'),
               measurement_label=('Recorded' if metrics.get('usage_complete', True) and {'input_tokens', 'output_tokens', 'llm_calls', 'cost_usd'} <= metrics.keys()
                                  else 'Partial') if metrics else 'Not recorded')
    for name in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens', 'llm_calls', 'provider_calls', 'repair_attempts', 'root_queue_ms', 'client_wait_ms'):
        row[name + '_label'] = str(metrics[name]) if name in metrics else '—'
    return row
