from dataclasses import replace
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator, ValidationError

from adaos.domain.application import ApplicationOperation
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.root_mcp.applications_plane import contracts


def operation():
    plan = {'schema': 'adaos.application.lifecycle_plan.v1', 'action': 'select_runtime',
        'application_id': 'fixture', 'target_position_id': 'private_stable',
        'source_version': '1.2.1', 'target_version': '1.2.0',
        'summary': 'Select retained Stable 1.2.0', 'data_policy': 'retain',
        'data_disposition': 'Keep the data of each edition.', 'required_apply_capability': 'applications.apply'}
    return ApplicationOperation(operation_id='applifecycle.fixture', application_id='fixture', kind='reconcile',
        status='planned', actor_ref='user:fixture', subnet_ref='subnet:fixture',
        plan_digest=canonical_payload_digest(plan), idempotency_key='fixture-reviewed-intent',
        expected_revision=0, revision=1, plan=plan)


@pytest.mark.parametrize('tool', ['applications.lifecycle.plan', 'applications.lifecycle.apply',
    'applications.lifecycle.publish', 'applications.lifecycle.recover', 'applications.cancel_operation',
    'applications.get_operation'])
def test_review_consumers_receive_one_typed_operation_at_the_same_result_path(tool):
    contract = next(item for item in contracts() if item.id == tool)
    schema = contract.output_schema['properties']['result']
    validator = Draft202012Validator(schema)
    for status in ('planned', 'applying', 'unknown', 'reconciling', 'succeeded', 'failed', 'cancelled'):
        result = replace(operation(), status=status).to_dict()
        validator.validate({'operation': result})
    broken = operation().to_dict()
    broken['status'] = 'completed'
    with pytest.raises(ValidationError):
        validator.validate({'operation': broken})


def test_dry_run_does_not_claim_an_operation_was_created():
    contract = next(item for item in contracts() if item.id == 'applications.lifecycle.plan')
    Draft202012Validator(contract.output_schema['properties']['result']).validate({
        'would_plan': True, 'action': 'select_runtime', 'application_id': 'fixture'})


@pytest.mark.parametrize('status,conflicts,task_status,notice', [
    ('planned', [], 'input_required', 'message'),
    ('planned', [{'component_ref': 'skill:shared', 'active_application_id': 'other'}], 'input_required', 'error'),
    ('applying', [], 'running', None),
    ('unknown', [], 'unknown', 'message'),
    ('succeeded', [], 'completed', None),
])
def test_check_operation_reports_exact_review_or_execution(monkeypatch, status, conflicts, task_status, notice):
    from adaos.sdk import applications
    from adaos.services.root_mcp.applications_plane import handlers

    original = operation()
    plan = {**original.plan, 'conflicts': conflicts, 'can_apply': not conflicts}
    recorded = replace(original, status=status, plan=plan, plan_digest=canonical_payload_digest(plan))

    def get_operation(operation_id):
        assert operation_id == recorded.operation_id
        return recorded

    monkeypatch.setattr(applications, '_service', lambda: SimpleNamespace(store=SimpleNamespace(get_operation=get_operation)))
    observed = handlers()['applications.get_operation']({'operation_id': recorded.operation_id}, dry_run=True)['operation']
    assert observed['task']['id'] == recorded.operation_id
    assert observed['task']['status'] == task_status
    assert observed['observed_at']
    assert observed['plan']['conflicts'] == conflicts
    if notice:
        assert observed['task'][notice]
    if status == 'planned':
        assert 'has not started' in observed['task'][notice]
        assert 'started_at' not in observed['task']
    assert 'progress' not in observed['task']
    assert 'task' not in recorded.to_dict()


def test_release_selection_contract_preserves_exact_identity_and_channel_authority():
    from adaos.sdk.applications import _release_read_model
    contract = next(item for item in contracts() if item.id == 'applications.list_releases')
    validator = Draft202012Validator(contract.output_schema['properties']['result'])
    release = _release_read_model({'application_id': 'fixture', 'version': '1.2.0',
        'release_digest': 'sha256:' + 'a' * 64, 'channels': ['stable'], 'lifecycle': 'trial',
        'published_at': '2026-11-03T10:00:00+00:00', 'project_release': {'version': '1.2.0'}})
    validator.validate({'releases': [release]})
    validator.validate({'releases': []})
    assert release['lifecycle'] == 'trial' and release['channels'] == ['stable']
    with pytest.raises(ValidationError):
        validator.validate({'releases': [{'version': '1.2.0'}]})
    with pytest.raises(ValidationError):
        validator.validate({'items': [release]})


def test_dashboard_collection_is_an_explicitly_published_read_path():
    contract = next(item for item in contracts() if item.id == 'applications.show')
    paths = contract.metadata['webui_data_binding']['result_paths']
    assert paths['dashboard_positions'] == 'response.result.application.dashboard.positions'
    record = contract.output_schema['properties']['result']['properties']['application']
    assert record['properties']['dashboard']['properties']['positions']['type'] == 'array'


@pytest.mark.parametrize("reason,retryable", [
    ("authoring_operation_profile_unprepared", True),
    ("distribution_operation_membership_changed", True),
    ("authoring_operation_source_unavailable", False),
])
def test_correlated_lifecycle_read_reports_native_owner_unavailability_not_empty(monkeypatch, reason, retryable):
    from adaos.sdk import applications
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.root_mcp.applications_plane import handlers
    from adaos.services.root_mcp_errors import RootMcpToolError

    def unavailable(*_args, **_kwargs):
        raise NavigationProjectionUnavailable(reason)

    monkeypatch.setattr(applications, "list_lifecycle_operations", unavailable)
    with pytest.raises(RootMcpToolError) as exc:
        handlers()["applications.lifecycle.operations"]({"application_id": "fixture"}, dry_run=False)
    assert exc.value.code == "application_registry_unavailable"
    assert exc.value.details == {"reason_code": reason, "retryable": retryable}


@pytest.mark.parametrize(("command", "sdk_name"), [
    ("applications.set_home_pin", "set_home_pinned"),
    ("applications.set_home_pins", "set_home_pinned_many"),
])
def test_mcp_home_pin_reports_the_current_choice_condition(monkeypatch, command, sdk_name):
    from adaos.sdk import applications
    from adaos.services.desktop_applications import DesktopPinChoicesUnavailable
    from adaos.services.root_mcp.applications_plane import handlers
    from adaos.services.root_mcp_errors import RootMcpToolError

    def unavailable(*_args, **_kwargs):
        raise DesktopPinChoicesUnavailable("desktop_pin_basis_preparing")

    monkeypatch.setattr(applications, sdk_name, unavailable)
    with pytest.raises(RootMcpToolError) as error:
        handlers()[command]({"application_id": "fixture", "pinned": True, "webspace_ids": ["desktop"]}, dry_run=False)
    assert error.value.code == "desktop_pin_choices_unavailable"
    assert error.value.details == {"reason_code": "desktop_pin_basis_preparing", "retryable": True}
