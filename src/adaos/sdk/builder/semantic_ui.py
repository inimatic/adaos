"""Stable SDK facade for bounded Builder semantic UI operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _service():
    from adaos.services.builder.semantic_ui import BuilderSemanticUIService

    return BuilderSemanticUIService.from_context()


def apply(operation: Mapping[str, Any], *, execution_metrics: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if operation.get("schema") == "adaos.builder.semantic_graph_change.v1":
        from adaos.services.builder.semantic_graph import SemanticGraphService
        return dict(SemanticGraphService.from_context().apply(operation, execution_metrics=execution_metrics))
    if execution_metrics is not None:
        raise ValueError('Proposal measurements require a managed semantic graph operation')
    return dict(_service().apply(operation))


def replay(document: Mapping[str, Any], ops, *, write_refs) -> dict[str, Any]:
    """Pure replay of retained semantic operations; no model or Application effects."""
    from adaos.services.builder.semantic_graph import reduce_graph
    return reduce_graph(document, ops, write_refs=write_refs)


def project_graph(document: Mapping[str, Any]) -> dict[str, Any]:
    """Return the canonical graph projection of a semantic-v2 source."""
    from adaos.services.builder.semantic_graph_model import semantic_document_to_graph
    return semantic_document_to_graph(document)


def validate_graph(graph: Mapping[str, Any]) -> dict[str, Any]:
    """Validate graph structure and exact semantic-v2 round-trip parity."""
    from adaos.services.builder.semantic_graph_model import validate_semantic_graph
    return validate_semantic_graph(graph)


def graph_dependencies(graph: Mapping[str, Any], refs) -> list[str]:
    """Resolve the dependency-closed semantic read set for graph refs."""
    from adaos.services.builder.semantic_graph_model import semantic_graph_dependency_closure
    return semantic_graph_dependency_closure(graph, refs)


def graph_diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Compare two canonical semantic graphs by stable node identity."""
    from adaos.services.builder.semantic_graph_model import semantic_graph_diff
    return semantic_graph_diff(before, after)


def verify_source(document: Mapping[str, Any], webui: Mapping[str, Any], *, project_ref: str) -> dict[str, Any]:
    from adaos.services.builder.semantic_graph import verify_baseline
    return verify_baseline(document, webui, project_ref=project_ref)


def recognizes_label_request(instruction: str) -> bool:
    from adaos.services.builder.semantic_label_requests import parse_request
    return parse_request(instruction) is not None


def patch_contract() -> dict[str, Any]:
    """Read exact UI patch selectors, expression schema and validation scope."""
    from adaos.services.builder.ui_patch_validation import patch_contract as contract
    return contract()


def validate_patch(document, operations, *, expected_digest, write_refs) -> dict[str, Any]:
    """Preview at most eight UI property changes without writing source."""
    from adaos.services.builder.ui_patch_validation import preview_patch
    return preview_patch(document, operations, expected_digest=expected_digest,write_refs=write_refs)


def describe_patch_target(document, target_ref, property_path, *, expected_digest) -> dict[str, Any]:
    """Read a source-bound ABI property contract without changing the target."""
    from adaos.services.builder.ui_patch_validation import describe_patch_target as describe
    return describe(document, target_ref, property_path, expected_digest=expected_digest)


def import_webui_commands(document: Mapping[str, Any]) -> dict[str, Any]:
    """Read the command graph of a supplied WebUI artifact."""
    from adaos.services.builder.webui_command_graph import import_commands

    return import_commands(document)


def preview_webui_command_menu(document: Mapping[str, Any], graph: Mapping[str, Any], *, menu=None) -> dict[str, Any]:
    """Compile a local navigation menu on the exact imported WebUI."""
    from adaos.services.builder.webui_command_graph import compile_presentation

    return compile_presentation(document, graph, menu=menu)


def validate_tool_arguments(arguments, input_schema) -> dict[str, Any]:
    """Validate concrete arguments using the exact tool input schema, no call."""
    from adaos.services.builder.ui_patch_validation import validate_tool_arguments as validate
    return validate(arguments,input_schema)


def prepare_label_request(*, project_ref: str, instruction: str, source_message_id: str,
                          expected_revision: str | None = None) -> dict[str, Any]:
    from adaos.services.builder.semantic_graph import SemanticGraphService
    return SemanticGraphService.from_context().prepare_label_request(
        project_ref=project_ref, instruction=instruction, source_message_id=source_message_id,
        expected_revision=expected_revision)


def recognizes_request(instruction: str) -> bool:
    from adaos.services.builder.semantic_edit_requests import parse_request
    return parse_request(instruction) is not None


def inspect(*, project_ref: str) -> dict[str, Any]:
    from adaos.services.builder.semantic_graph import SemanticGraphService
    return SemanticGraphService.from_context().inspect(project_ref=project_ref)


def record_turn_timing(*, meta: Mapping[str, Any], stage: str, timings: Mapping[str, Any]) -> dict[str, Any]:
    from adaos.services.turn_timing import record_turn_timing as record
    return record(meta=meta, stage=stage, timings=timings)


def admit(*, project_ref: str, instruction: str, source_message_id: str, write_refs=None, write_properties=None,
          operation_kinds=None, max_ops=1, expected_publication_ref: str | None = None,
          expected_revision: str | None = None, require_human_decision: bool = False) -> dict[str, Any]:
    """Freeze a bounded edit; an exact Prototype address must still be current when admitted."""
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    if operation_kinds is None:
        selected = [prop for properties in (write_properties or {}).values() for prop in properties]
        operation_kinds = (sorted({('view.scope.value.set' if prop.startswith('scope_filters.') else
            'command.guard.value.set' if prop == 'guard.when.value' else
            'surface.inspection.selection.set' if prop == 'fixture.initial_selection_ref' else
            'view.fields.reorder' if prop == 'field_refs' else 'label.set') for prop in selected})
            if selected else ['label.set', 'view.fields.reorder'])
    return SemanticAdmissionService.from_context().begin(project_ref=project_ref, instruction=instruction,
        source_message_id=source_message_id, write_refs=write_refs, write_properties=write_properties,
        operation_kinds=operation_kinds, max_ops=max_ops, expected_publication_ref=expected_publication_ref,
        expected_revision=expected_revision, require_human_decision=require_human_decision)


def prepare_proposal(*, project_ref: str, admission_id: str, proposal: Mapping[str, Any]) -> dict[str, Any]:
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    return SemanticAdmissionService.from_context().prepare(project_ref=project_ref, admission_id=admission_id, proposal=proposal)


def present_options(*, project_ref: str, admission_id: str, proposals, conversation_id: str,
                    principal_scope, webspace_id: str, locale: str = "en", channel_id: str = "builder",
                    route_id: str = "dialog", thread_id: str | None = None,
                    channel_metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Freeze admitted alternatives and present the exact decision to the bound authors."""
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.semantic_options import present_options as bind

    result = bind(
        SemanticAdmissionService.from_context(), project_ref=project_ref, admission_id=admission_id,
        proposals=proposals, conversation_id=conversation_id, principal_scope=principal_scope, locale=locale,
        webspace_id=webspace_id, thread_id=thread_id,
    )
    return _deliver_decision(result, conversation_id=conversation_id, webspace_id=webspace_id, channel_id=channel_id,
                             route_id=route_id, thread_id=thread_id, channel_metadata=channel_metadata)


def present_model_decision(*, project_ref: str, admission_id: str, conversation_id: str,
                           principal_scope, webspace_id: str, locale: str = "en", channel_id: str = "builder",
                           route_id: str = "dialog", thread_id: str | None = None,
                           channel_metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Present only the exact frozen decision of a completed attended model admission."""
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.semantic_options import present_model_decision as bind

    result = bind(SemanticAdmissionService.from_context(), project_ref=project_ref, admission_id=admission_id,
                  conversation_id=conversation_id, principal_scope=principal_scope, locale=locale,
                  webspace_id=webspace_id, thread_id=thread_id)
    return _deliver_decision(result, conversation_id=conversation_id, webspace_id=webspace_id, channel_id=channel_id,
                             route_id=route_id, thread_id=thread_id, channel_metadata=channel_metadata)


def _deliver_decision(result, *, conversation_id, webspace_id, channel_id, route_id, thread_id, channel_metadata):
    from adaos.sdk import chat
    from adaos.services.builder.semantic_options import OWNER

    presentation = chat.present(
        result["interaction"], conversation_id=conversation_id, owner=OWNER, webspace_id=webspace_id,
        channel_id=channel_id, route_id=route_id, thread_id=thread_id, meta=channel_metadata,
        request_id=result["option_set"]["option_set_id"],
    )
    return {**result, "delivery": presentation}


def propose(*, project_ref: str, admission_id: str, model: str, reasoning_effort='high',
            max_tokens=32768, timeout_s=300, output_mode='bounded_ops',
            ai_resource_ref: str | None = None, subscription_output_policy: str | None = None,
            ai_expected_binding: str | None = None) -> dict[str, Any]:
    """Propose an admitted Prototype edit without changing execution authority.

    Root retains its bounded API profile. Personal ChatGPT requires explicit
    resource selection and subscription_output_policy='provider_default';
    max_tokens is not sent on that route and is not a subscription spend cap.
    Automation, tools and general generation are not admitted by this opt-in.
    """
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.semantic_proposer import SemanticProposer
    return SemanticProposer(SemanticAdmissionService.from_context()).propose(project_ref=project_ref,
        admission_id=admission_id, model=model, reasoning_effort=reasoning_effort, max_tokens=max_tokens,
        timeout_s=timeout_s, output_mode=output_mode, ai_resource_ref=ai_resource_ref,
        subscription_output_policy=subscription_output_policy, ai_expected_binding=ai_expected_binding)


def prepare_request(*, project_ref: str, instruction: str, source_message_id: str,
                    expected_revision: str | None = None) -> dict[str, Any]:
    from adaos.services.builder.semantic_graph import SemanticGraphService
    return SemanticGraphService.from_context().prepare_request(
        project_ref=project_ref, instruction=instruction, source_message_id=source_message_id,
        expected_revision=expected_revision)


def proposal_observation(*, project_ref: str, admission_id: str) -> dict[str, Any]:
    """Bounded job evidence, including failed/invalid proposals; no private payloads."""
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.semantic_graph import _read
    service = SemanticAdmissionService.from_context()
    _root, path = service._location(project_ref, admission_id)
    model_path = path.with_suffix('.model.json')
    if not model_path.is_file():
        return {'status': 'not_submitted', 'model_calls': 0}
    retained = _read(model_path)
    metrics = retained.get('execution_metrics') or {}
    return {'status': retained.get('status'), 'root_job_id': retained.get('job_id'),
            'provider_job_id': retained.get('job_id'),
            'ai_resource_ref': (retained.get('request') or {}).get('ai_resource_ref'),
            'execution_metrics': metrics, 'model_calls': metrics.get('llm_calls', int(bool(retained.get('job_id'))))}


__all__ = ["apply", "replay", "project_graph", "validate_graph", "graph_dependencies", "graph_diff",
           "verify_source", "recognizes_label_request", "prepare_label_request",
           "recognizes_request", "prepare_request", "inspect", "record_turn_timing", "admit", "prepare_proposal",
           "present_options", "present_model_decision", "propose", "proposal_observation",
           "patch_contract", "describe_patch_target", "validate_patch", "validate_tool_arguments",
           "import_webui_commands", "preview_webui_command_menu"]
