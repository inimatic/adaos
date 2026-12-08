"""Exact local executor declaration and binding checks.

The Application authority is independent of the selected provider. These
checks consume the provider's *actual active slot* and the same resolved
manifest that supplies the existing policy evaluator's tool contract.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    ComponentBinding, InvocationAdmissionError, InvocationEnvelope, InvocationLaunch, InvocationPrincipal,
)
from adaos.services.skill.tool_contract import tool_contract_from_manifest
from .invocation_authority import ComponentRequirement, SelectedAuthority


_MAX_RESOLVED_MANIFEST_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class PreparedInvocation:
    launch: InvocationLaunch
    principal: InvocationPrincipal
    selected: SelectedAuthority
    requirement: ComponentRequirement
    binding: ComponentBinding
    contract: Mapping[str, Any]
    deadline_at: float | None


def _active_manifest(manager: Any, skill_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        status = manager.runtime_status(skill_name)
        path = Path(str(status.get("resolved_manifest") or ""))
        if not path.is_file() or path.stat().st_size > _MAX_RESOLVED_MANIFEST_BYTES:
            raise InvocationAdmissionError("binding_unavailable", "resolved_manifest_unavailable")
        manifest = json.loads(path.read_bytes().decode("utf-8"))
        if not isinstance(manifest, dict):
            raise InvocationAdmissionError("binding_unavailable", "resolved_manifest_invalid")
        return status, manifest
    except InvocationAdmissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "active_runtime_unavailable") from exc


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
        source = Path(str(manifest.get("source") or "")).resolve()
        expected_source = (paths.src_dir / "skills" / skill_name).resolve()
        if (
            source != expected_source
            or Path(str(status["resolved_manifest"])).resolve() != paths.resolved_manifest.resolve()
        ):
            raise InvocationAdmissionError("binding_mismatch", "active_slot_source_mismatch")
    except InvocationAdmissionError:
        raise
    except (OSError, ValueError, KeyError, AttributeError, RuntimeError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "active_slot_unavailable") from exc
    return f"slot:{version}:{slot}"


def prepare_component_binding(
    manager: Any, requirement: ComponentRequirement, public_tool: str,
) -> tuple[ComponentBinding, dict[str, Any]]:
    skill_name = requirement.component_ref.removeprefix("skill:")
    packages = [
        package for package in requirement.provider.release.project_release.components
        if package.key == requirement.component_ref and package.digest == requirement.package_digest
    ]
    if len(packages) != 1:
        raise InvocationAdmissionError("binding_mismatch", "provider_package_not_declared")
    package = packages[0]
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
    binding = ComponentBinding(
        component_ref=requirement.component_ref, package_digest=package.digest,
        package_version=package.version, entry_point=f"{skill_name}.{public_tool}",
        contract_digest=canonical_payload_digest(contract),
        runtime_slot_ref=slot_ref, provider=requirement.provider.identity,
        package_manifest_digest=package.manifest_digest,
        resolved_manifest_digest=canonical_payload_digest(manifest),
    )
    return binding, contract


def verify_component_binding(
    manager: Any, binding: ComponentBinding, *,
    status: Mapping[str, Any] | None = None, manifest: dict[str, Any] | None = None,
) -> None:
    """Recheck at the receiver/actual execution fence, not a cached allow."""
    skill_name = binding.component_ref.removeprefix("skill:")
    public_tool = binding.entry_point.removeprefix(skill_name + ".")
    if status is None or manifest is None:
        status, manifest = _active_manifest(manager, skill_name)
    slot_ref = _verify_runtime_identity(
        manager, skill_name, status=status, manifest=manifest,
        runtime_root_ref=binding.provider.runtime_root_ref,
        version=binding.package_version, package_digest=binding.package_digest,
        package_manifest_digest=binding.package_manifest_digest,
    )
    if (
        slot_ref != binding.runtime_slot_ref
        or canonical_payload_digest(manifest) != binding.resolved_manifest_digest
        or canonical_payload_digest(tool_contract_from_manifest(manifest, public_tool)) != binding.contract_digest
    ):
        raise InvocationAdmissionError("binding_mismatch", "runtime_contract_changed")


def verify_current_invocation_access(ctx: Any, envelope: InvocationEnvelope) -> None:
    """Fence the actual acceptance point against changed current policy inputs.

    The original evaluator observed the entire addressed subject grant set,
    not just a chosen grant id. A later insertion, revocation or review makes
    that observation stale. This is a recheck of owner facts, not a second
    permission evaluator or a cached allow.
    """
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications.access import application_grant_set_digest
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_runtime import personalization_access_service
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.scenario.webspace_runtime import observe_invocation_materialization

    authority_ctx = getattr(ctx, "authority_context", None) or ctx
    state = Path(getattr(ctx, "authority_state_dir", None) or authority_ctx.paths.state_dir())
    principal = envelope.principal
    session_id = principal.session_ref.removeprefix("session:") if principal.session_ref else None
    try:
        origin = envelope.origin
        observed = observe_invocation_materialization(
            origin.webspace_id, origin.materialization_generation, origin.scenario_id,
            modal_id=origin.modal_ref, launcher_id=origin.launcher_ref,
        )
        if observed.materialization_digest != origin.materialization_digest:
            raise InvocationAdmissionError("context_stale", "materialization_changed_before_acceptance")
        with use_ctx(authority_ctx):
            access = personalization_access_service(authority_ctx)
            desktop = DesktopAccessService(access=access)
            transport = DesktopPrincipal(principal.actor, session_id)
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
        grants = tuple(ApplicationStore(state).list_application_access_grants(
            envelope.application.application_id, subject_ref=principal.subject.ref(), require_addressed=True,
        ))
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
    except InvocationAdmissionError:
        raise
    except CallerAccessDenied as exc:
        raise InvocationAdmissionError("not_authorized", "desktop_authority_changed") from exc
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        raise InvocationAdmissionError("authority_invalid", "current_policy_unavailable") from exc
