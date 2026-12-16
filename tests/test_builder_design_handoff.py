import pytest

from adaos.services.builder.design_handoff import build_task, resolve_task, retain_task, verify_task


def prototype():
    return {'object_type': 'scenario', 'object_id': 'launch-review', 'generation': 5,
            'active_phase': 'prototype', 'prototype': {'head_revision': '002'},
            'change': {'change_id': 'launch-change', 'request': 'Review the result.'}}


def test_design_task_keeps_the_brief_and_exact_prototype_basis():
    state = prototype()
    instruction = 'Согласовать бриф и вернуть результат с замечанием.'
    task = build_task(state, statement=instruction, locale='ru-RU')
    assert task['statement'] == instruction
    assert task['designer_prompt'].endswith(instruction)
    assert task['locale'] == 'ru' and task['base_revision'] == '002'
    assert verify_task(task, state) == task


@pytest.mark.parametrize('change', [
    {'object_id': 'other-project'}, {'prototype': {'head_revision': '003'}},
    {'prototype': {'head_revision': '002', 'publication_ref': 'new-source'}},
    {'change': {'change_id': 'launch-change', 'request': 'Change the rollout criteria.'}},
])
def test_a_stale_or_different_design_task_requires_a_new_handoff(change):
    state = prototype()
    task = build_task(state, statement='Review the selected result.', locale='en')
    with pytest.raises(ValueError, match='current Prototype'):
        verify_task(task, {**state, **change})


def test_preview_navigation_does_not_invalidate_the_retained_design_task(tmp_path):
    state = prototype()
    task = retain_task(state, statement='Review the selected result.', locale='en', state_dir=tmp_path)
    observed = {**state, 'generation': 6, 'preview': {'active': True}}
    assert resolve_task(task, observed, state_dir=tmp_path) == build_task(state, statement=task['statement'], locale='en')


def test_legacy_task_still_uses_its_original_generation_fence():
    state = prototype()
    task = build_task(state, statement='Review the selected result.', locale='en', bind_prototype_basis=False)
    assert verify_task(task, state) == task
    with pytest.raises(ValueError, match='current Prototype'):
        verify_task(task, {**state, 'generation': 6})


def test_replaced_designer_text_cannot_change_the_user_statement():
    state = prototype()
    task = build_task(state, statement='Review the selected result.', locale='en')
    with pytest.raises(ValueError, match='current Prototype'):
        verify_task({**task, 'statement': 'Publish a live service.'}, state)


def test_designer_cannot_substitute_an_unretained_even_rehashed_task(tmp_path):
    state = prototype()
    original = retain_task(state, statement='Use the Prototype fixtures.', locale='en', state_dir=tmp_path)
    verified = resolve_task(original, state, state_dir=tmp_path)
    assert verified['statement'] == original['statement']
    replacement = build_task(state, statement='Publish the service to external users.', locale='en')
    with pytest.raises(ValueError, match='differs'):
        resolve_task({**replacement, 'task_ref': original['task_ref']}, state, state_dir=tmp_path)
    with pytest.raises(ValueError, match='retain'):
        resolve_task(replacement, state, state_dir=tmp_path)
