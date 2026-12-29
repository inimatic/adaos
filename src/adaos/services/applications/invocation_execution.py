"""Exact executor declaration and binding checks.

The Application authority is independent of the selected provider. These
checks consume the provider's *actual active slot* and the same resolved
manifest that supplies the existing policy evaluator's tool contract.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import threading
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    ComponentBinding, InvocationAdmissionError, InvocationEnvelope, InvocationLaunch, InvocationPrincipal,
    InvocationRequest, LogicalOperationAddress,
)
from adaos.domain.resource_declaration import LocalResourceDeclarationBinding
from adaos.services.skill.tool_contract import tool_contract_from_manifest
from .invocation_authority import ComponentRequirement, SelectedAuthority

if TYPE_CHECKING:
    from .cbs_activation import ActiveApplicationBindingObservation


# The UI and tool bridge still attach these routing/context fields to the
# argument mapping. A closed application input schema does not have to repeat
# them. If the application declares a field, validate it like any other input.
_TRANSPORT_INPUT_FIELDS = frozenset({
    "_meta", "webspace_id", "workspace_id", "scenario_id", "current_scenario",
    "node_id", "target_node_id", "controller_endpoint_id",
    "controller_surface_instance_id", "controller_device_ref",
    "controller_playback_target_id",
})
_WORKSPACE_LOCKS_GUARD = threading.RLock()
_WORKSPACE_LOCKS: dict[str, threading.RLock] = {}


def workspace_execution_lock(skill_name: str) -> threading.RLock:
    key = str(skill_name or "").strip()
    with _WORKSPACE_LOCKS_GUARD:
        lock = _WORKSPACE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WORKSPACE_LOCKS[key] = lock
        return lock


def _input_validation_reason(error: Any) -> str:
    """Report only schema-owned field names and the failed constraint."""
    import re

    path = list(error.absolute_schema_path)
    fields = [
        str(path[index + 1])
        for index, part in enumerate(path[:-1])
        if part == "properties"
    ]
    if error.validator == "required" and isinstance(error.instance, Mapping):
        missing = next((field for field in error.validator_value if field not in error.instance), None)
        if missing is not None:
            fields.append(str(missing))
    # Do not expose input values, dynamic map keys, or instance reprs.
    field = ".".join(fields) if fields else "arguments"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", field):
        field = "arguments"
    constraint = str(error.validator or "invalid")
    if not re.fullmatch(r"[A-Za-z0-9_]+", constraint):
        constraint = "invalid"
    return f"input_schema_invalid:{field[:45]}:{constraint[:25]}"


def _compile_input_contract(schema: dict[str, Any] | bool):
    from jsonschema import Draft202012Validator, FormatChecker
    from referencing import Registry
    from referencing.jsonschema import DRAFT202012

    Draft202012Validator.check_schema(schema)
    registry = Registry()
    resolver = registry.resolver_with_root(DRAFT202012.create_resource(schema))
    declared = set()
    branches = [(schema, resolver)]
    seen = set()
    def enqueue(item, current):
        branches.append((item, current.in_subresource(DRAFT202012.create_resource(item))))

    while branches:
        branch, current = branches.pop()
        if not isinstance(branch, Mapping) or id(branch) in seen:
            continue
        seen.add(id(branch))
        declared.update((branch.get("properties") or {}).keys())
        declared.update(branch.get("required") or ())
        for key in ("allOf", "anyOf", "oneOf"):
            for item in branch.get(key) or ():
                enqueue(item, current)
        for key in ("if", "then", "else"):
            if key in branch:
                enqueue(branch[key], current)
        for item in (branch.get("dependentSchemas") or {}).values():
            enqueue(item, current)
        for key in ("$ref", "$dynamicRef"):
            if key in branch:
                resolved = current.lookup(branch[key])
                branches.append((resolved.contents, resolved.resolver))
    return Draft202012Validator(
        schema, registry=registry, format_checker=FormatChecker(),
    ), frozenset(declared)


@lru_cache(maxsize=128)
def _cached_input_contract(schema_bytes: bytes):
    return _compile_input_contract(json.loads(schema_bytes))


def validate_component_input(
    manifest: Mapping[str, Any], public_tool: str, payload: Mapping[str, Any],
) -> None:
    """Validate the resolved package's declared inputs before durable acceptance.

    Older packages with no declared input schema keep their existing behavior.
    Format checks use the local standard checker; references may resolve within
    this schema, never by fetching a document from the network.
    """
    tool = manifest["tools"][public_tool]
    validate_operation_input((tool.get("schema") or {}).get("input"), payload)


def validate_operation_input(
    schema: Any, payload: Mapping[str, Any], *,
    unresolved: frozenset[tuple[str | int, ...]] = frozenset(),
) -> None:
    """Apply the same input rule to an exact prepared or actual declaration."""
    from jsonschema.exceptions import SchemaError
    from referencing.exceptions import Unresolvable

    if schema is None or schema == {}:
        return
    if not isinstance(schema, (dict, bool)):
        raise InvocationAdmissionError("binding_unavailable", "input_schema_invalid")
    try:
        encoded = json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        # Bound the cache by both entry count and input bytes. Schema contents
        # are part of the key; a changed package cannot inherit old validation.
        validator, declared = (
            _cached_input_contract(encoded) if len(encoded) <= 64 * 1024
            else _compile_input_contract(schema)
        )
        arguments = {
            key: value for key, value in payload.items()
            if key not in _TRANSPORT_INPUT_FIELDS or key in declared
        }
        errors = validator.iter_errors(arguments)
        error = next((error for error in errors if _input_error_is_definite(error, unresolved)), None)
    except (SchemaError, Unresolvable, TypeError, ValueError, RecursionError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "input_schema_invalid") from exc
    if error is not None:
        raise InvocationAdmissionError("invalid_input", _input_validation_reason(error))


def _input_error_is_definite(error: Any, unresolved: frozenset[tuple[str | int, ...]]) -> bool:
    if not unresolved:
        return True
    path = tuple(error.absolute_path)
    if any(path[:len(unknown)] == unknown for unknown in unresolved):
        return False
    if any(keyword in error.absolute_schema_path for keyword in ("then", "else", "dependentSchemas")):
        return False
    if error.validator in {"additionalProperties", "required"}:
        return True
    # A value-dependent error on a container can change when a binding inside
    # it resolves. Sibling literal fields still have a definite result.
    return not any(unknown[:len(path)] == path for unknown in unresolved)


@dataclass(frozen=True, slots=True)
class PreparedComponentRuntime:
    binding: ComponentBinding
    contract: dict[str, Any]
    status: dict[str, Any]
    manifest: dict[str, Any]


@dataclass(frozen=True, slots=True)
class PreparedInvocation:
    """Current launch and effect declaration, not an accepted execution."""

    launch: InvocationLaunch
    principal: InvocationPrincipal
    selected: SelectedAuthority
    requirement: ComponentRequirement
    # Only the exact prepared logical profile may enter policy evaluation
    # without a runtime slot. An executable envelope always has a binding.
    binding: ComponentBinding | None
    contract: Mapping[str, Any]
    deadline_at: float | None
    request: InvocationRequest
    logical_address: LogicalOperationAddress | None = None
    logical_binding: ActiveApplicationBindingObservation | None = None
    component_runtime: PreparedComponentRuntime | None = None


def _validate_logical_output_schema(schema: Any) -> None:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise InvocationAdmissionError("binding_unavailable", "logical_output_schema_invalid") from exc


def prepare_semantic_operation_contract(
    requirement: ComponentRequirement, public_tool: str, logical_binding: ActiveApplicationBindingObservation,
) -> dict[str, Any]:
    """Project exact CBS policy for actor admission, without a local slot."""
    if logical_binding.package != requirement.package or logical_binding.operation_tool != public_tool:
        raise InvocationAdmissionError("binding_mismatch", "logical_operation_contract_changed")
    if logical_binding.operation_policy is None:
        raise InvocationAdmissionError("binding_unavailable", "logical_operation_policy_unavailable")
    contract = logical_binding.operation_policy.runtime_contract()
    if not contract["side_effects"]:
        raise InvocationAdmissionError("authority_invalid", "tool_effect_undeclared")
    _validate_logical_output_schema(logical_binding.operation_contract["output_schema"])
    return contract


def _active_manifest(manager: Any, skill_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        status, manifest = manager.observe_active_runtime(skill_name)
        status = status if isinstance(status, dict) else {}
        if status.get("ready") is not True:
            reason = status.get("active_selection_reason")
            if reason not in ("runtime_activation_pending", "runtime_activation_failed"):
                reason = "resolved_manifest_unavailable"
            raise InvocationAdmissionError("binding_unavailable", reason)
        if not isinstance(manifest, dict):
            raise InvocationAdmissionError("binding_unavailable", "resolved_manifest_invalid")
        return status, manifest
    except InvocationAdmissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "active_runtime_unavailable") from exc


def _same_runtime_path(value: str, expected: Path) -> bool:
    actual = Path(value)
    return str(actual) == str(expected) or actual.resolve() == expected.resolve()


def _verify_runtime_identity(
    manager: Any, skill_name: str, *,
    status: Mapping[str, Any], manifest: dict[str, Any],
    runtime_root_ref: str, version: str, package_digest: str,
    package_manifest_digest: str,
) -> str:
    if (
        status.get("ready") is not True
        or status.get("active") is not True
        or status.get("active_selection_valid") is not True
        or status.get("deactivated")
    ):
        raise InvocationAdmissionError("binding_unavailable", "active_runtime_not_ready")
    slot = status.get("active_slot")
    actual_root = str(getattr(manager.ctx.paths, "runtime_channel_ref", "workspace"))
    if (
        actual_root != runtime_root_ref or slot not in {"A", "B"}
        or status.get("version") != version
        or status.get("package_digest") != package_digest
        or status.get("package_manifest_digest") != package_manifest_digest
        or manifest.get("name") != skill_name or manifest.get("version") != version
        or manifest.get("slot") != slot
    ):
        raise InvocationAdmissionError("binding_mismatch", "active_package_identity_changed")
    # A selected runtime manifest must address its real active slot, not a
    # source/manifest from an unrelated checkout. This is an owner check, not
    # a runtime path supplied by the InvocationRequest.
    try:
        paths = manager._runtime_env(skill_name).build_slot_paths(version, slot)
        if (
            not _same_runtime_path(str(manifest.get("source") or ""), paths.src_dir / "skills" / skill_name)
            or not _same_runtime_path(str(status["resolved_manifest"]), paths.resolved_manifest)
        ):
            raise InvocationAdmissionError("binding_mismatch", "active_slot_source_mismatch")
    except InvocationAdmissionError:
        raise
    except (OSError, ValueError, KeyError, AttributeError, RuntimeError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "active_slot_unavailable") from exc
    return f"slot:{version}:{slot}"


def prepare_component_binding(
    manager: Any, requirement: ComponentRequirement, public_tool: str, *,
    logical_binding: ActiveApplicationBindingObservation | None = None,
) -> tuple[ComponentBinding, dict[str, Any]]:
    prepared = prepare_component_runtime(manager, requirement, public_tool, logical_binding=logical_binding)
    return prepared.binding, prepared.contract


def prepare_component_runtime(
    manager: Any, requirement: ComponentRequirement, public_tool: str, *,
    logical_binding: ActiveApplicationBindingObservation | None = None,
) -> PreparedComponentRuntime:
    """Keep the verified slot declaration with its exact request binding."""
    skill_name = requirement.component_ref.removeprefix("skill:")
    package = requirement.package
    status, manifest = _active_manifest(manager, skill_name)
    slot_ref = _verify_runtime_identity(
        manager, skill_name, status=status, manifest=manifest,
        runtime_root_ref=requirement.provider.identity.runtime_root_ref,
        version=package.version, package_digest=package.digest,
        package_manifest_digest=package.manifest_digest,
    )
    tools = manifest.get("tools")
    if not isinstance(tools, dict) or not isinstance(tools.get(public_tool), dict):
        raise InvocationAdmissionError("binding_unavailable", "tool_not_declared")
    contract = tool_contract_from_manifest(manifest, public_tool)
    if not contract["side_effects"]:
        raise InvocationAdmissionError("authority_invalid", "tool_effect_undeclared")
    if logical_binding is not None:
        operation = logical_binding.operation_contract
        schema = tools[public_tool].get("schema")
        if (
            logical_binding.package != package
            or logical_binding.operation_tool != public_tool
            or not isinstance(schema, Mapping)
            or schema.get("input") != operation["input_schema"]
            or schema.get("output") != operation["output_schema"]
        ):
            raise InvocationAdmissionError("binding_mismatch", "logical_operation_contract_changed")
        # A prepared semantic declaration can be resolved without a local
        # active runtime. The actual executor still must match it exactly.
        prepared_policy = logical_binding.operation_policy
        if prepared_policy is not None:
            if canonical_payload_digest(contract) != prepared_policy.digest:
                raise InvocationAdmissionError("binding_mismatch", "logical_operation_policy_changed")
            contract = prepared_policy.runtime_contract()
        # Also apply this check to old locally prepared deliveries.
        _validate_logical_output_schema(operation["output_schema"])
    binding = ComponentBinding(
        component_ref=requirement.component_ref, package_digest=package.digest,
        package_version=package.version, entry_point=f"{skill_name}.{public_tool}",
        contract_digest=canonical_payload_digest(contract),
        runtime_slot_ref=slot_ref, provider=requirement.provider.identity,
        package_manifest_digest=package.manifest_digest,
        resolved_manifest_digest=canonical_payload_digest(manifest),
    )
    return PreparedComponentRuntime(binding, contract, status, manifest)


def validate_logical_output(binding: ActiveApplicationBindingObservation, value: Any) -> None:
    """Validate the exact selected operation's output without external schema reads."""
    validate_operation_output(binding.operation_contract["output_schema"], value)


def validate_operation_output(schema: Any, value: Any) -> None:
    from jsonschema.exceptions import SchemaError
    from referencing.exceptions import Unresolvable

    try:
        encoded = json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        validator, _ = (_cached_input_contract(encoded) if len(encoded) <= 64 * 1024
                        else _compile_input_contract(schema))
        error = next(validator.iter_errors(value), None)
    except (SchemaError, Unresolvable, TypeError, ValueError, RecursionError) as exc:
        raise InvocationAdmissionError("execution_failed", "logical_output_schema_unavailable") from exc
    if error is not None:
        # Do not disclose returned data or dynamic schema error instance.
        raise InvocationAdmissionError("execution_failed", "logical_output_contract_invalid")


def validate_member_worker_output(manifest: Mapping[str, Any], public_tool: str, value: Any) -> Any:
    from fastapi.encoders import jsonable_encoder
    from adaos.services.policy.invocation import current_invocation_attempt
    from .invocation_attempt import MemberInvocationAttempt

    attempt = current_invocation_attempt()
    if not isinstance(attempt, MemberInvocationAttempt):
        raise InvocationAdmissionError("authority_invalid", "member_execution_identity_required")
    result = jsonable_encoder(value)
    schema = manifest["tools"][public_tool]["schema"]["output"]
    validate_operation_output(schema, result)
    attempt.validate_result(canonical_payload_digest({"result": result}))
    return result


def verify_component_binding(
    manager: Any, binding: ComponentBinding, *,
    status: Mapping[str, Any] | None = None, manifest: dict[str, Any] | None = None,
    resource_binding_sink: list[LocalResourceDeclarationBinding | None] | None = None,
    executor_runtime_root_ref: str | None = None,
) -> dict[str, Any]:
    """Recheck at the receiver/actual execution fence, not a cached allow."""
    skill_name = binding.component_ref.removeprefix("skill:")
    public_tool = binding.entry_point.removeprefix(skill_name + ".")
    if status is None or manifest is None:
        status, manifest = _active_manifest(manager, skill_name)
    slot_ref = _verify_runtime_identity(
        manager, skill_name, status=status, manifest=manifest,
        runtime_root_ref=executor_runtime_root_ref or binding.provider.runtime_root_ref,
        version=binding.package_version, package_digest=binding.package_digest,
        package_manifest_digest=binding.package_manifest_digest,
    )
    contract = tool_contract_from_manifest(manifest, public_tool)
    if (
        slot_ref != binding.runtime_slot_ref
        or canonical_payload_digest(manifest) != binding.resolved_manifest_digest
        or canonical_payload_digest(contract) != binding.contract_digest
    ):
        raise InvocationAdmissionError("binding_mismatch", "runtime_contract_changed")
    if resource_binding_sink is not None:
        resource_binding = None
        if "resource_declaration_binding" in manifest:
            try:
                from adaos.services.resources.local import declaration_paths

                resource_binding = LocalResourceDeclarationBinding.from_mapping(
                    manifest["resource_declaration_binding"],
                )
                if (
                    resource_binding.component_ref != binding.component_ref
                    or resource_binding.package_digest != binding.package_digest
                    or resource_binding.package_manifest_digest != binding.package_manifest_digest
                    or {item.path for item in resource_binding.declarations} != set(declaration_paths(manifest))
                ):
                    raise ValueError("resource declaration binding differs from exact slot")
            except (ValueError, TypeError, KeyError) as exc:
                raise InvocationAdmissionError("binding_mismatch", "runtime_resource_declarations_changed") from exc
        resource_binding_sink.append(resource_binding)
    return contract


def verify_current_invocation_access(ctx: Any, envelope: InvocationEnvelope) -> ApplicationAccessGrant:
    """The existing actor fence also brackets any current logical route read."""
    if envelope.executor_node_ref != envelope.admitted_by:
        from .invocation_attempt import MemberInvocationAttempt
        from adaos.domain.node_identity import node_identity_token
        from adaos.services.policy.invocation import current_invocation_attempt, invocation_is_executing

        attempt = current_invocation_attempt()
        config = getattr(ctx, "config", None)
        if (not invocation_is_executing() or not isinstance(attempt, MemberInvocationAttempt) or attempt.envelope != envelope
                or getattr(config, "role", None) != "member"
                or envelope.executor_node_ref != "node:" + node_identity_token(getattr(config, "node_id", ""))):
            raise InvocationAdmissionError("binding_unavailable", "member_execution_required")
        return attempt.verify_access()
    grant = _verify_current_application_access(ctx, envelope)
    if envelope.logical_target is not None:
        from .logical_invocation import verify_current_logical_invocation

        verify_current_logical_invocation(ctx, envelope)
        # Logical placement can require several independent native owner
        # observations. Do not lengthen the existing actor/subject/grant
        # validity window by treating its first read as sufficient.
        grant = _verify_current_application_access(ctx, envelope)
    return grant


def _verify_current_application_access(ctx: Any, envelope: InvocationEnvelope) -> ApplicationAccessGrant:
    """Fence the actual acceptance point against changed current policy inputs.

    The original evaluator observed the addressed subject grant set for this
    execution scope. A later insertion, revocation or review in that scope
    makes the observation stale. Recheck the current owner records.
    """
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications.access import (
        application_grant_set_digest, application_grants_for_context, application_intent_digest,
    )
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_runtime import personalization_access_service
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.policy.invocation import current_invocation_attempt, invocation_is_executing
    from adaos.services.scenario.webspace_runtime import observe_invocation_materialization
    from .invocation_attempt import ContinuationInvocationAttempt
    from .invocation_authority import ApplicationInvocationAuthority
    from .read_observation import read_phase

    authority_ctx = getattr(ctx, "authority_context", None) or ctx
    state = Path(getattr(ctx, "authority_state_dir", None) or authority_ctx.paths.state_dir())
    principal = envelope.principal
    session_id = principal.session_ref.removeprefix("session:") if principal.session_ref else None
    try:
        origin = envelope.origin
        attempt = current_invocation_attempt()
        if isinstance(attempt, ContinuationInvocationAttempt) and attempt.envelope == envelope and invocation_is_executing():
            attempt.verify_lease()
            ApplicationInvocationAuthority(state).recheck(envelope.application)
        else:
            observed = observe_invocation_materialization(
                origin.webspace_id, origin.materialization_generation, origin.scenario_id,
                modal_id=origin.modal_ref, launcher_id=origin.launcher_ref,
            )
            if observed.materialization_digest != origin.materialization_digest:
                raise InvocationAdmissionError("context_stale", "materialization_changed_before_acceptance")
        with read_phase("access_desktop"), use_ctx(authority_ctx):
            access = personalization_access_service(authority_ctx)
            desktop = DesktopAccessService(access=access)
            transport = DesktopPrincipal(principal.actor, session_id)
            with access.read_batch():
                desktop.require_attachment(transport, envelope.origin.webspace_id)
                subject, session_ref = desktop.invocation_subject(transport)
                if subject != principal.subject or session_ref != principal.session_ref:
                    raise InvocationAdmissionError("not_authorized", "invocation_subject_changed")
                if principal.device_trusted and principal.device_ref and (
                    principal.actor != access.owner or session_id is not None
                ):
                    device_id = principal.device_ref.removeprefix("device:")
                    device = access.store.get_device_key(device_id)
                    session = access.store.get_session(session_id) if session_id else None
                    session_device = (session or {}).get("device_id")
                    if (
                        not device or str(device.get("status") or "active") != "active"
                        or device_id != session_device and str(device.get("user_id") or "") != principal.subject.id
                    ):
                        raise InvocationAdmissionError("not_authorized", "invocation_device_changed")
        with read_phase("access_grant_set"):
            observed_grants = ApplicationStore(state).list_application_access_grants(
                envelope.application.application_id, subject_ref=principal.subject.ref(), require_addressed=True,
            )
            intent_digest = None
            if envelope.logical_target is not None and envelope.logical_target.address.resource_ref is not None:
                skill = envelope.binding.component_ref.removeprefix("skill:")
                tool = envelope.binding.entry_point.removeprefix(f"{skill}.")
                intent_digest = application_intent_digest(
                    launch_id=envelope.origin.launch_id, request_id=envelope.control.request_id,
                    tool_ref=f"tool:{skill}:{tool}", input_digest=envelope.input_digest,
                )
            grants = application_grants_for_context(
                observed_grants, runtime_root_ref=envelope.application.runtime_root_ref, intent_digest=intent_digest,
            )
        if application_grant_set_digest(grants) != envelope.grant_set_digest:
            raise InvocationAdmissionError("not_authorized", "application_grant_set_changed")
        grant = next((item for item in grants if item.grant_id == envelope.grant_ref), None)
        if (
            grant is None or grant.status != "active" or grant.revision != envelope.grant_revision
            or grant.reviewed_permission_profile_digest != envelope.application.permission_profile_digest
            or grant.expires_at is not None
            and datetime.fromisoformat(grant.expires_at.replace("Z", "+00:00")) <= datetime.now(timezone.utc)
        ):
            raise InvocationAdmissionError("not_authorized", "application_grant_no_longer_current")
        resource_ref = envelope.logical_target.address.resource_ref if envelope.logical_target is not None else None
        if resource_ref is not None and resource_ref not in grant.partition_scope:
            raise InvocationAdmissionError("not_authorized", "resource_scope_mismatch")
        return grant
    except InvocationAdmissionError:
        raise
    except CallerAccessDenied as exc:
        raise InvocationAdmissionError("not_authorized", "desktop_authority_changed") from exc
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        raise InvocationAdmissionError("authority_invalid", "current_policy_unavailable") from exc
