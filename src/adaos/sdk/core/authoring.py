"""Capability-gated platform authoring from an isolated Application runtime.

Only explicit SDK authoring operations enter this context. Application data,
credentials, execution ports and the immutable Trial paths stay isolated.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import inspect
from pathlib import Path
from typing import Any


_CAPABILITY = "applications.develop"
_MUTATION_EFFECTS = frozenset({
    "local_write", "runtime_write", "destructive", "external_write",
})


def _require_admitted_authoring(ctx, effect: str) -> None:
    """Authorize one Core-defined operation, not every permission of a tool.

    The public tool's effect and its primary permission are distinct from the
    development capability required to enter this SDK facade. Compatibility
    packages declared both capabilities, but selected the primary by effect.
    Never substitute a broader owner credential, approval, or resource scope.
    """
    from adaos.domain.application_access import evaluate_application_access
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.personalization_runtime import personalization_access_service
    from adaos.services.policy.caller import CallerAccessDenied, current_caller
    from adaos.services.policy.invocation import (
        current_accepted_executor_facts, current_envelope,
    )
    from adaos.services.policy.skill_capabilities import require_skill_capability
    from adaos.services.skill.tool_contract import normalize_side_effects, READ_ONLY_SIDE_EFFECTS

    envelope = current_envelope()
    facts = current_accepted_executor_facts()
    skill = ctx.skill_ctx.get()
    if (
        envelope is None or facts is None or skill is None
        or current_caller() != envelope.principal.actor
        or envelope.binding.component_ref != f"skill:{skill.name}"
    ):
        raise CallerAccessDenied("invocation_authoring_executor_mismatch")
    parent_effect = normalize_side_effects(envelope.effect)
    if effect == "observe":
        allowed = parent_effect in READ_ONLY_SIDE_EFFECTS | _MUTATION_EFFECTS | {
            "ui_navigation", "external_io",
        }
    elif effect == "navigate":
        allowed = parent_effect == "ui_navigation" or parent_effect in _MUTATION_EFFECTS
    elif effect == "mutate":
        allowed = parent_effect in _MUTATION_EFFECTS
    elif effect == "primary":
        # Unreviewed/mixed-effect methods retain the exact primary gate.
        # Declaring development somewhere in a tool's skill is not an
        # attestation that every authoring effect fits that tool.
        allowed = (
            parent_effect in _MUTATION_EFFECTS
            and envelope.permission_id == _CAPABILITY
        )
    else:
        allowed = False
    if not allowed:
        raise CallerAccessDenied("invocation_authoring_effect_ceiling")
    if _CAPABILITY not in facts.component_permissions:
        raise CallerAccessDenied("invocation_authoring_capability_undeclared")

    require_skill_capability(ctx, _CAPABILITY)
    if envelope.permission_id == _CAPABILITY:
        # A tool that explicitly uses the primary authoring permission already
        # has its exact role/resource/approval decision. No secondary grant
        # inference is necessary, and the operation effect remains bounded.
        from adaos.sdk import access

        access.require(_CAPABILITY)
        return

    owner = getattr(ctx, "authority_context", None) or ctx
    state = Path(getattr(ctx, "authority_state_dir", None) or owner.paths.state_dir())
    try:
        release = ApplicationStore(state).get_release(
            envelope.application.application_id, envelope.application.release_digest,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise CallerAccessDenied("invocation_authoring_release_unavailable") from exc
    if release.permission_profile.digest != envelope.application.permission_profile_digest:
        raise CallerAccessDenied("invocation_authoring_profile_changed")
    declaration = release.permission_profile.declaration_for(_CAPABILITY)
    if declaration is None:
        raise CallerAccessDenied("invocation_authoring_permission_undeclared")
    # No secondary per-operation approval or resource-scoped delegation is
    # manufactured from the parent's decision. Only durable, unqualified
    # authoring permissions can use this compatibility adapter.
    if declaration.authorization_details or declaration.approval_policy not in {
        "grant_on_install", "owner_only",
    }:
        raise CallerAccessDenied("invocation_authoring_approval_required")
    principal = envelope.principal
    if declaration.approval_policy == "owner_only" and (
        principal.subject != personalization_access_service(owner).owner
    ):
        raise CallerAccessDenied("invocation_authoring_owner_required")
    decision = evaluate_application_access(
        profile=release.permission_profile,
        roles=release.application_roles,
        grant=facts.grant,
        permission_id=_CAPABILITY,
        app_capability=_CAPABILITY,
        actor_chain={
            "application_id": envelope.application.application_id,
            "subject_ref": principal.subject.ref(),
            "user_ref": principal.subject.ref() if principal.subject.kind == "user" else "",
            "component_ref": envelope.binding.component_ref,
            "tool_ref": f"tool:{skill.name}:{envelope.binding.entry_point.removeprefix(skill.name + '.')}",
            "device_ref": principal.device_ref,
            "device_trusted": principal.device_trusted,
            "session_ref": principal.session_ref,
            "session_trusted": principal.session_trusted,
            "webspace_id": envelope.origin.webspace_id,
        },
        component_capabilities=facts.component_permissions,
    )
    if decision.decision != "allow":
        raise CallerAccessDenied("invocation_authoring_access_denied:" + decision.reason_code)


def _require_authoring_access(*, effect: str = "primary") -> None:
    """For existing explicit checks inside Core-owned SDK authoring methods."""
    from adaos.sdk import access
    from adaos.sdk.core._ctx import require_ctx
    from adaos.services.policy.invocation import current_envelope

    if current_envelope() is None:
        access.require(_CAPABILITY)
    else:
        _require_admitted_authoring(require_ctx("sdk.authoring"), effect)


@contextmanager
def _authoring_context(feature: str, *, effect: str):
    from adaos.services.agent_context import get_ctx, use_ctx
    from adaos.services.policy.caller import CallerAccessDenied

    try:
        ctx = get_ctx()
    except RuntimeError:
        # Pure metadata operations and pre-bootstrap contract tests do not
        # acquire authority merely by importing or inspecting SDK functions.
        yield None
        return
    owner = getattr(ctx, "authority_context", None)
    from adaos.services.policy.invocation import current_envelope

    envelope = current_envelope()
    if owner is None and envelope is None:
        yield ctx
        return
    skill = ctx.skill_ctx.get()
    if skill is None:
        raise CallerAccessDenied("authoring_skill_scope_missing")
    if owner is not None and (owner is ctx or owner.skill_ctx.get() is not skill):
        raise CallerAccessDenied("authoring_skill_scope_mismatch")
    from adaos.services.policy.skill_capabilities import require_skill_capability
    from adaos.sdk import access

    # The sealed consumer must declare the capability, and the authenticated
    # caller must hold it. Neither actor/tool arguments nor an owner filesystem
    # path are an authorization receipt. Keep the same bound SkillContext and
    # caller/Application ContextVars while entering the platform service.
    if envelope is not None:
        # Check every operation, including nested calls whose context already
        # points to the owner. Reaching the owner is not a mutation permit.
        _require_admitted_authoring(ctx, effect)
        with use_ctx(owner or ctx):
            yield owner or ctx
    else:
        require_skill_capability(ctx, _CAPABILITY)
        with use_ctx(owner):
            access.require(_CAPABILITY)
            yield owner


@contextmanager
def development_context(feature: str):
    """Compatibility bridge for explicit authoring, with the primary gate."""
    with _authoring_context(feature, effect="primary") as ctx:
        yield ctx


def _govern(function, *, effect: str = "primary"):
    if getattr(function, "__adaos_authoring_operation__", False):
        return function
    feature = f"{function.__module__}.{function.__name__}"
    if inspect.iscoroutinefunction(function):
        @wraps(function)
        async def operation(*args, **kwargs):
            with _authoring_context(feature, effect=effect):
                return await function(*args, **kwargs)
    else:
        @wraps(function)
        def operation(*args, **kwargs):
            with _authoring_context(feature, effect=effect):
                return function(*args, **kwargs)
    operation.__adaos_authoring_operation__ = True
    operation.__adaos_authoring_effect__ = effect
    return operation


def bind_authoring_operations(
    module: Any, names=None, *, exclude=(), observe=(), navigate=(), mutate=(),
):
    """Bind SDK operations; only reviewed names may use a lower effect."""
    if (set(observe) & set(navigate) or set(observe) & set(mutate)
            or set(navigate) & set(mutate)):
        raise ValueError("ambiguous authoring operation effect")
    for name in names if names is not None else tuple(vars(module)):
        function = getattr(module, name, None)
        if (name.startswith("_") or name in exclude or not inspect.isfunction(function)
                or function.__module__ != module.__name__):
            continue
        effect = (
            "observe" if name in observe else "navigate" if name in navigate
            else "mutate" if name in mutate else "primary"
        )
        setattr(module, name, _govern(function, effect=effect))


__all__: list[str] = []
