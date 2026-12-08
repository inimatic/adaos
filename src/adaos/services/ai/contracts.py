"""Portable CBS seam; private sessions and admission stay in Core.

M1 ships one built-in binding. Semantic package selection of alternative
providers is intentionally not a runtime dependency of personal ChatGPT.
"""
from adaos.domain.capability_binding_state import BindingDefinition, CapabilityContract


def _object(properties=None, required=()):
    return {'type': 'object', 'properties': properties or {}, 'required': list(required),
            'additionalProperties': False}


def operation_schemas(version='1.4.0'):
    """Portable SDK operation shapes; no account/token or consumer authority input."""
    job_id = {'type': 'string', 'minLength': 1}
    submission = _object({
        'request_id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
        'resource_ref': {'type': 'string', 'minLength': 1},
        'model': {'type': 'string', 'minLength': 1},
        'expected_binding': {'type': 'string', 'minLength': 1},
        'inputs': {'type': 'array', 'items': _object({
            'role': {'enum': ['user', 'assistant', 'developer']},
            'content': {'type': 'string'}}, ('role', 'content'))},
        'instructions': {'type': 'string'}, 'web_search': {'type': 'boolean'},
        'reasoning_effort': {'type': 'string'}, 'text': {'type': 'object'},
        'toolset': _object({'id': {'const': 'builder.prototype.guidance'},
            'library_digest': {'type': 'string', 'pattern': '^sha256:[a-f0-9]{64}$'}}, ('id', 'library_digest'))},
        ('request_id', 'resource_ref', 'model', 'expected_binding', 'inputs'))
    attempt = {'type': 'object', 'required': ['job_id', 'status', 'output_text'],
        'properties': {'job_id': job_id,
            'status': {'enum': ['queued', 'running', 'completed', 'failed', 'cancelled', 'interrupted']},
            'output_text': {'type': 'string'}, 'usage': {'type': 'object'},
            'citations': {'type': 'array'}, 'error': {'type': ['string', 'null']},
            'tool_telemetry': {'type': 'object'}}}
    if version == '1.0.0':
        submission['properties'].pop('toolset')
        attempt['properties'].pop('tool_telemetry')
    elif version in {'1.2.0', '1.3.0', '1.4.0'}:
        submission['properties']['toolset']['properties']['required_fragment_ids'] = {
            'type': 'array', 'maxItems': 32, 'uniqueItems': True,
            'items': {'type': 'string', 'pattern': '^[a-z][a-z0-9_.]{0,63}$'}}
    elif version != '1.1.0':
        raise ValueError('unsupported AI contract version')
    if version == '1.4.0':
        view = _object({'project': {'type': 'object'}, 'process': {'type': 'object'},
            **{name: {'type': 'array', 'maxItems': limit, 'items': {'type': 'object'}}
               for name, limit in [('projects', 32), ('actions', 64), ('reviews', 16)]}},
            ('project', 'process', 'projects', 'actions', 'reviews'))
        history = _object({'available': {'type': 'boolean'}, 'messages': {'type': 'array', 'maxItems': 6,
            'items': _object({'role': {'enum': ['user', 'assistant']}, 'text': {'type': 'string', 'maxLength': 768}},
                             ('role', 'text'))}}, ('available', 'messages'))
        props = submission['properties']
        props['toolset'] = {'oneOf': [props['toolset'],
            _object({'id': {'const': 'builder.conversation.turn'}, 'view': view}, ('id', 'view')),
            _object({'id': {'const': 'builder.conversation.dialogue'}, 'view': view, 'history': history,
                     'evidence': {'type': 'array', 'maxItems': 16, 'items': _object(
                         {k: {'type': 'string', 'minLength': 1, 'maxLength': n} for k, n in
                          [('project_ref', 180), ('source_ref', 256), ('revision', 180), ('summary', 768)]},
                         ('project_ref', 'revision', 'source_ref', 'summary'))}},
                    ('id', 'view', 'history', 'evidence'))]}
    operations = {
        'models': (_object({'refresh': {'type': 'boolean'}}),
                   _object({'models': {'type': 'array', 'items': {'type': 'object'}}}, ('models',))),
        'submit': (submission, attempt),
        'observe': (_object({'job_id': job_id}, ('job_id',)), attempt),
        'cancel': (_object({'job_id': job_id}, ('job_id',)), attempt),
    }
    if version in {'1.3.0', '1.4.0'}:
        observation = _object({
            'job_id': job_id, 'request_id': {'type': 'string'},
            'input_digest': {'type': 'string'}, 'status': attempt['properties']['status'],
            'usage': {'type': 'object'}, 'telemetry': {'type': 'object'}},
            ('job_id','request_id','input_digest','status','usage','telemetry'))
        snapshot = _object({
            'schema': {'const': 'adaos.ai.execution_scope_snapshot.v1'},
            'observed_at': {'type': 'string'}, 'source': {'const': 'core.ai.attempts'},
            'anchor_job_id': job_id, 'consumer': {'type': 'string'},
            'scope': {'enum': ['trusted_invocation_snapshot','single_unqualified_attempt']},
            'turn_scope': {'type': ['string','null']},
            'observations': {'type': 'array', 'minItems': 1, 'maxItems': 16, 'items': observation},
            'job_set_complete_as_of_read': {'const': True},
            'submission_closed': {'const': False}, 'whole_turn_accounting_complete': {'const': False}},
            ('schema','observed_at','source','anchor_job_id','consumer','scope','turn_scope',
             'observations','job_set_complete_as_of_read','submission_closed','whole_turn_accounting_complete'))
        operations['execution_snapshot'] = (_object({'job_id': job_id}, ('job_id',)), snapshot)
    return operations


def inference_contract(version='1.4.0'):
    return CapabilityContract.create(capability_ref='capability:ai.inference', version=version,
        title='Personal AI inference', operations=tuple({'operation_id': op,
            'input_schema': schemas[0], 'output_schema': schemas[1],
            'errors': ['not_authorized', 'connection_changed', 'provider_unavailable', 'idempotency_conflict']}
            for op, schemas in operation_schemas(version).items()),
        invariants=('credentials-remain-in-core', 'explicit-resource-and-model', 'no-implicit-paid-fallback'),
        effects=('external-inference', 'personal-subscription-usage'),
        authority_requirements=('ai.inference', 'resource-owner'), dependencies=(), state_ports=(),
        conformance_refs=('ai-personal-foreground-v1',))


def chatgpt_binding(version='1.4.0'):
    contract = inference_contract(version)
    return BindingDefinition.create(binding_definition_ref='binding-definition:ai.inference.openai-chatgpt',
        version=version, capability_ref=contract.capability_ref, capability_version=contract.version,
        entry_protocol='adaos-sdk-ai-v1', implementation_entrypoint='ai.openai-chatgpt',
        state_support=(), modes=('production',), environment_constraints={'profile_classes': ['local'], 'provider_features': ['text-streaming', 'personal-subscription']},
        authority_requirements=('ai.inference', 'resource-owner'),
        conformance_obligations=('ai-personal-foreground-v1',))


def install_contracts(state_dir):
    """Index Core's built-in semantics in the existing portable CBS catalog.

    No package delivery/evidence, delegation, or activated BindingInstance is
    fabricated. A future provider package must pass normal CBS admission.
    """
    from pathlib import Path
    from adaos.services.capability_binding_state.catalog import PortableContractCatalog
    catalog = PortableContractCatalog(Path(state_dir) / 'capability-binding-state' / 'portable')
    catalog.put_many(tuple(record for version in ('1.0.0', '1.1.0', '1.2.0', '1.3.0', '1.4.0')
        for record in (inference_contract(version), chatgpt_binding(version))))


def connection_status_contract():
    """Public management read, independent of the inference-provider contract."""
    return {
        'method': 'adaos.sdk.ai.status', 'arguments': {},
        'authorization': 'Verified resource owner and declaring ai.inference skill. Other users receive PermissionError.',
        'effects': 'Reads local connection and saved proof. No provider request, token refresh or model inference.',
        'fields': {
            'connected': 'bool: a local session exists',
            'plan_enabled': 'bool: the session permits plan inference',
            'pending': 'bool: browser sign-in is currently pending',
            'needs_reauth': 'bool: the session requires renewed sign-in',
            'legacy_migration_available': 'bool: a legacy connection can be adopted',
            'connection_state': ['connected', 'connecting', 'disconnected', 'reconnect_required',
                                 'permission_required', 'session_key_missing', 'session_unreadable', 'storage_unavailable'],
            'probe.status': ['idle', 'running', 'completed', 'failed'],
            'inference_verified': 'bool: saved proof matches the current enabled registration',
            'verified_model': 'string: model of the last matching proof',
            'verified_at': 'string: time of the last matching proof',
        },
        'proof': 'Show verified_model and verified_at only with plan_enabled and inference_verified. '
                 'The most recent probe can fail after an earlier success. A verified model and the model selected by the user are separate.',
        'presentation': 'Allowlist connection and proof fields. On older Core, connection_state may be absent. '
                        'Handle unknown states as unavailable. Never publish raw status, error, probe.error, email, binding_ref or authentication URLs.',
        'actions': {
            'adaos.sdk.ai.connect': 'Explicit user action. The official sign-in URL may be opened in the browser. During pending sign-in, continue the same attempt.',
            'adaos.sdk.ai.cancel_sign_in': 'Cancel the current pending sign-in.',
            'adaos.sdk.ai.verify': 'Explicit user action when plan_enabled. Starts one asynchronous model check using plan resources.',
            'adaos.sdk.ai.disconnect': 'Confirm the owner intends to disconnect the session for all consumers.',
            'adaos.sdk.ai.adopt_context_chat_connection': 'Legacy adoption requires explicit confirmation.',
        },
        'action_authorization': 'Verified resource owner and declaring ai.connections.manage skill.',
        'invalidation': {'topic': 'ai.connection.changed', 'payload': {}, 'resource_tag': 'ai.connection.status',
                         'on_change': 'Read status again in the current owner scope.'},
    }


def describe_capability():
    return {'contract': inference_contract().to_dict(), 'binding': chatgpt_binding().to_dict(),
        'implementation': 'core_builtin', 'sdk_module': 'adaos.sdk.ai',
        'management_application': 'subscription_status', 'consumer_depends_on_management_app': False,
        'connection_status': connection_status_contract(),
        'required_skill_capabilities': ['ai.inference'],
        'project_requirement': 'capability:ai.inference@^1.0.0',
        'execution_snapshot_requirement': 'capability:ai.inference@^1.3.0',
        'builder_dialogue_requirement': 'capability:ai.inference@^1.4.0',
        'cbs_intent': {'schema': 'adaos.builder.cbs_intent.v1', 'requirements': [{
            'id': 'personal-ai', 'capability_ref': 'capability:ai.inference',
            'contract_range': '^1.0.0', 'origin': 'human_explicit', 'locality': 'local_only',
            'privacy': 'owner-authorized-external-inference', 'required_authorities': ['ai.inference']}]},
        'portable_provider_activation': 'requires_delivery_and_evidence',
        'authority': 'Verified resource owner plus declaring skill; CBS never grants subscription access',
        'workflow': ['status: require plan_enabled and capture binding_ref',
            'models: select an advertised model explicitly',
            'submit: stable request_id and expected_binding; no provider retry or paid fallback',
            'job: observe the same attempt after a foreground timeout',
            'execution_snapshot: read this consumer/owner cohort as of now; not turn closure',
            'cancel: explicit cancellation'],
        'out_of_scope': ['automation', 'family_delegation', 'alternative_provider_activation']}
