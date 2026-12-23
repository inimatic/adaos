from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from adaos.sdk import ai
from adaos.services.ai.contracts import inference_contract, chatgpt_binding, install_contracts
from adaos.services.builder.personal_prototype import PersonalBuilderJobs


def metadata():
    return {'builder_ai_resource_ref': ai.RESOURCE_REF, 'builder_llm_model': 'test-model',
        'builder_subscription_output_policy': 'provider_default',
        'builder_ai_expected_binding': 'frozen-binding'}


def test_observing_a_failed_personal_job_preserves_its_typed_limit(monkeypatch):
    rejection = {'kind': 'quota', 'http_status': 200, 'code': 'subscription_sharing_usage_limit_exceeded'}
    monkeypatch.setattr(ai, 'submit', lambda **kwargs: {'status': 'failed', 'output_text': '',
                        'error': 'plan limit', 'tool_telemetry': {'provider_rejection': rejection}})
    with pytest.raises(ai.AccountError) as caught:
        list(ai.stream(model='selected', inputs=[], expected_binding='frozen-binding'))
    assert caught.value.provider_rejection == rejection


def test_full_prototype_preserves_identity_and_never_forwards_root_only_options(monkeypatch):
    calls = []
    monkeypatch.setattr(ai, 'submit', lambda **kw: calls.append(kw) or {
        'job_id': 'ai-full', 'status': 'queued', 'output_text': ''})
    monkeypatch.setattr(ai, 'job', lambda job_id: {
        'job_id': job_id, 'status': 'completed', 'output_text': '{}',
        'usage': {'input_tokens': 5, 'output_tokens': 2}, 'funding_source': 'personal_subscription'})
    jobs = PersonalBuilderJobs(metadata())
    submitted = jobs.submit([{'role': 'system', 'content': 'Rules'}, {'role': 'user', 'content': 'Build'}],
        model='test-model', request_id='stable-intent', temperature=1, max_tokens=64000,
        prompt_cache_retention='24h', prompt_cache_key='root-only',
        reasoning={'effort': 'high'}, text={'format': {'type': 'json_object'}})
    assert calls == [{'request_id': 'stable-intent', 'model': 'test-model',
        'inputs': [{'role': 'user', 'content': 'Build'}], 'instructions': 'Rules',
        'expected_binding': 'frozen-binding', 'resource_ref': ai.RESOURCE_REF,
        'reasoning_effort': 'high', 'text': {'format': {'type': 'json_object'}}}]
    result = jobs.wait(submitted['job_id'], base_url=jobs.base_url, timeout_s=0)
    assert result['status'] == 'succeeded' and result['telemetry']['usage']['input_tokens'] == 5
    assert 'cost' not in result['telemetry'] and len(calls) == 1


def test_personal_builder_retains_screenshot_parts_and_high_reasoning(monkeypatch):
    from adaos.sdk.llm.media import image_input
    from adaos.services.ai.service import _validate_builder_image_input

    screenshot = image_input(b'\x89PNG\r\n\x1a\nknown screenshot', media_type='image/png', detail='high')
    parts = [{'type': 'input_text', 'text': 'Target layout'},
             {'type': 'input_image', 'image_url': screenshot['data_url'], 'detail': 'high'}]
    calls = []
    monkeypatch.setattr(ai, 'submit', lambda **kw: calls.append(kw) or {'job_id': 'ai-image', 'status': 'queued'})

    PersonalBuilderJobs(metadata()).submit([{'role': 'user', 'content': parts}],
        model='test-model', request_id='exact-screenshot', reasoning={'effort': 'high'})

    assert calls[0]['inputs'] == [{'role': 'user', 'content': parts}]
    assert calls[0]['reasoning_effort'] == 'high'
    _validate_builder_image_input(calls[0]['inputs'])
    with pytest.raises(ValueError, match='inline_png_required'):
        _validate_builder_image_input([{'role': 'user', 'content': [
            {'type': 'input_image', 'image_url': 'https://example.invalid/screenshot.png', 'detail': 'high'}]}])


@pytest.mark.parametrize('options', [{'tools': [{'type': 'mcp'}]}, {'tool_choice': 'auto'},
    {'stream_protocol': 'jsonl'}, {'profile_scope': 'automation'}, {'model': 'different-model'}])
def test_personal_prototype_forbids_tool_and_model_fallback(monkeypatch, options):
    monkeypatch.setattr(ai, 'submit', lambda **_: pytest.fail('Rejected request reached provider'))
    with pytest.raises(ValueError):
        PersonalBuilderJobs(metadata()).submit([{'role': 'user', 'content': 'Build'}],
            request_id='one', **{'model': 'test-model', **options})


def test_personal_observer_timeout_does_not_cancel_or_resubmit(monkeypatch):
    monkeypatch.setattr(ai, 'job', lambda job_id: {'job_id': job_id, 'status': 'running'})
    monkeypatch.setattr(ai, 'submit', lambda **_: pytest.fail('Observer resubmitted'))
    monkeypatch.setattr(ai, 'cancel', lambda *_: pytest.fail('Observer cancelled'))
    from adaos.sdk.llm.llm_client import LlmJobWaitTimeout
    with pytest.raises(LlmJobWaitTimeout) as error:
        PersonalBuilderJobs(metadata()).wait('ai-slow', timeout_s=0)
    assert error.value.observation['provider_job_id'] == 'ai-slow'
    assert error.value.observation['resubmitted'] is False


def test_personal_submission_reconciliation_retains_core_request_identity(monkeypatch):
    calls = []
    monkeypatch.setattr(ai, 'submit', lambda **kw: calls.append(kw) or {
        'job_id': 'original-job', 'status': 'running', 'output_text': ''})
    jobs = PersonalBuilderJobs(metadata())
    result = jobs.reconcile_submission([{'role': 'user', 'content': 'Build'}],
        model='test-model', request_id='original-request')
    assert result['job_id'] == 'original-job'
    assert calls[0]['request_id'] == 'original-request'
    assert calls[0]['expected_binding'] == 'frozen-binding'
    assert calls[0]['inputs'] == [{'role': 'user', 'content': 'Build'}]


@pytest.mark.parametrize('count',[None, True, -1, '1'])
def test_personal_result_never_invents_a_provider_call(count):
    result = PersonalBuilderJobs._result({'status':'failed','tool_telemetry':{'provider_calls':count}})
    assert 'provider_calls' not in result['telemetry']


@pytest.mark.parametrize('count',[0,1,2])
def test_personal_result_preserves_explicit_provider_counter(count):
    result = PersonalBuilderJobs._result({'status':'completed','tool_telemetry':{'provider_calls':count}})
    assert result['telemetry']['provider_calls'] == count


def test_ai_cbs_contract_is_discoverable_but_never_grants_or_fabricates_activation(tmp_path):
    from adaos.services.capability_binding_state.catalog import PortableContractCatalog
    from adaos.services.builder.cbs_intent import validate_cbs_intent
    descriptor = ai.describe_capability()
    validate_cbs_intent(descriptor['cbs_intent'])
    assert descriptor['consumer_depends_on_management_app'] is False
    assert descriptor['implementation'] == 'core_builtin'
    assert descriptor['portable_provider_activation'] == 'requires_delivery_and_evidence'
    install_contracts(tmp_path)
    install_contracts(tmp_path)
    catalog = PortableContractCatalog(tmp_path / 'capability-binding-state/portable')
    assert catalog.matching_capabilities('capability:ai.inference', '^1.0.0')[0].digest == inference_contract().digest
    version = descriptor['contract']['version']
    assert catalog.matching_bindings('capability:ai.inference', version)[0].digest == chatgpt_binding().digest
    assert catalog.matching_bindings('capability:ai.inference', '1.3.0')[0].digest == chatgpt_binding('1.3.0').digest
    assert catalog.matching_bindings('capability:ai.inference', '1.2.0')[0].digest == chatgpt_binding('1.2.0').digest
    assert catalog.matching_bindings('capability:ai.inference', '1.1.0')[0].digest == chatgpt_binding('1.1.0').digest
    assert catalog.matching_bindings('capability:ai.inference', '1.0.0')[0].digest == chatgpt_binding('1.0.0').digest
    operation = next(op for op in descriptor['contract']['operations'] if op['operation_id'] == 'submit')
    valid = {'resource_ref': ai.RESOURCE_REF, 'model': 'test-model', 'request_id': 'intent',
        'expected_binding': 'binding', 'inputs': [{'role': 'user', 'content': 'Hi'}]}
    schema = Draft202012Validator(operation['input_schema'])
    schema.validate(valid)
    assert list(schema.iter_errors({**valid, 'access_token': 'forbidden'}))
