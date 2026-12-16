"""Export an owner's Prototype task for a design-only pass."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adaos.services.builder_context import digest
from adaos.services.context_control import ContextControlService


_INSTRUCTIONS = {
    'en': (
        'Create an interactive design candidate for the product brief below. Show the goal, the next decision, '
        'the selected result and its evidence. Design the initial, waiting, returned and completed states that '
        'the brief actually needs. Keep essential data and decisions reachable on a narrow screen. Use clearly '
        'illustrative data. Give distinct alternatives named variants in the HTML. The result is a design reference '
        'for Builder and does not establish additional requirements, integrations or permissions.'
    ),
    'ru': (
        'Подготовьте интерактивный дизайн прототипа по брифу ниже. Покажите цель, ближайшее решение, '
        'выбранный результат и данные для проверки. Изобразите начальное состояние, ожидание решения, '
        'возврат и завершение, где этого требует бриф. На узком экране сохраните основные данные и действия. '
        'Используйте учебные примеры. Если предложите несколько решений, дайте каждому своё название в HTML. '
        'Builder использует результат как дизайн-референс. Требования, интеграции и разрешения определяет исходное задание.'
    ),
}


def build_task(workflow: Mapping[str, Any], *, statement: str, locale: str,
               bind_prototype_basis: bool = True) -> dict[str, Any]:
    """Keep the original user statement distinct from the designer's instructions."""
    scenario = workflow.get('object_id')
    generation = workflow.get('generation')
    if not scenario or workflow.get('object_type') != 'scenario' or type(generation) is not int:
        raise ValueError('A retained scenario workflow is required for a design task')
    if workflow.get('archived') or workflow.get('active_phase') != 'prototype':
        raise ValueError('A design reference applies during Prototype')
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError('The Prototype brief is required')
    language = 'ru' if locale.lower().startswith('ru') else 'en'
    prototype = workflow.get('prototype') or {}
    change = workflow.get('change') or {}
    source = {
        'schema': 'adaos.builder.design_task.v1',
        'project_ref': f'scenario:{scenario}',
        'workflow_generation': generation,
        'base_revision': prototype.get('head_revision'),
        'locale': language,
        'statement': statement.strip(),
    }
    if bind_prototype_basis:
        source['prototype_basis_digest'] = digest({
            'revision': prototype.get('head_revision'),
            'publication_ref': prototype.get('publication_ref'),
            'change': {key: change.get(key) for key in ('change_id', 'change_set_id', 'request', 'issues')},
        })
    return {
        **source,
        'source_digest': digest(source),
        'designer_prompt': f"{_INSTRUCTIONS[language]}\n\n{source['statement']}",
    }


def verify_task(task: Mapping[str, Any], workflow: Mapping[str, Any]) -> dict[str, Any]:
    """A changed owner revision or request needs a new designer task."""
    statement, locale = task.get('statement'), task.get('locale')
    if not isinstance(statement, str) or not isinstance(locale, str):
        raise ValueError('A complete design task is required')
    has_basis = 'prototype_basis_digest' in task
    # Navigation and read projections may increase the workflow generation.
    # The retained revision and the originating change still govern the task.
    basis = {**workflow, 'generation': task.get('workflow_generation')} if has_basis else workflow
    expected = build_task(basis, statement=statement, locale=locale, bind_prototype_basis=has_basis)
    if dict(task) != expected:
        raise ValueError('The design task no longer matches the current Prototype request')
    return expected


def retain_task(workflow, *, statement, locale, state_dir=None):
    task = build_task(workflow, statement=statement, locale=locale)
    receipt = ContextControlService(state_dir=state_dir).put_artifact(task)
    return {**task, 'task_ref': receipt['ref']}


def resolve_task(task, workflow, *, state_dir=None):
    """Use the task prepared by Core before accepting a designer's reference."""
    ref = task.get('task_ref')
    if not isinstance(ref, str) or not ref.startswith('artifact://context/sha256/'):
        raise ValueError('Prepare and retain the design task in Builder first')
    stored = ContextControlService(state_dir=state_dir).get_artifact(ref)
    if not isinstance(stored, Mapping) or dict(task) != {**stored, 'task_ref': ref}:
        raise ValueError('The design handoff differs from the task prepared in Builder')
    return verify_task(stored, workflow)
