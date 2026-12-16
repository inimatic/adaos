import pytest

from adaos.services.builder.design_handoff import build_task, verify_task


def prototype():
    return {'object_type': 'scenario', 'object_id': 'launch-review', 'generation': 5,
            'active_phase': 'prototype', 'prototype': {'head_revision': '002'}}


def test_design_task_keeps_the_brief_and_exact_prototype_basis():
    state = prototype()
    instruction = 'Согласовать бриф и вернуть результат с замечанием.'
    task = build_task(state, statement=instruction, locale='ru-RU')
    assert task['statement'] == instruction
    assert task['designer_prompt'].endswith(instruction)
    assert task['locale'] == 'ru' and task['base_revision'] == '002'
    assert verify_task(task, state) == task


@pytest.mark.parametrize('change', [
    {'generation': 6}, {'object_id': 'other-project'}, {'prototype': {'head_revision': '003'}},
])
def test_a_stale_or_different_design_task_requires_a_new_handoff(change):
    state = prototype()
    task = build_task(state, statement='Review the selected result.', locale='en')
    with pytest.raises(ValueError, match='current Prototype'):
        verify_task(task, {**state, **change})


def test_replaced_designer_text_cannot_change_the_user_statement():
    state = prototype()
    task = build_task(state, statement='Review the selected result.', locale='en')
    with pytest.raises(ValueError, match='current Prototype'):
        verify_task({**task, 'statement': 'Publish a live service.'}, state)
