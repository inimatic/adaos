"""Verified Application invocation context, bound only by trusted runtime ingress."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Mapping


_APPLICATION: ContextVar[dict[str, Any] | None] = ContextVar(
    "adaos_verified_application",
    default=None,
)


def current_application() -> dict[str, Any] | None:
    from .invocation import current_envelope

    value = _APPLICATION.get()
    envelope = current_envelope()
    if envelope is not None:
        # Preserve legacy presentation/approval metadata, but the admitted
        # identity and permission ceiling come from the same immutable record
        # used by the execution fence. A provider is not the authority owner.
        identity = envelope.application
        skill_name = envelope.binding.component_ref.removeprefix("skill:")
        return {
            **(value or {}),
            "application_id": identity.application_id,
            "release_digest": identity.release_digest,
            "permission_profile_digest": identity.permission_profile_digest,
            "runtime_root_ref": identity.runtime_root_ref,
            "runtime_source": "workspace" if identity.runtime_root_ref == "workspace" else "trial",
            "component_ref": envelope.binding.component_ref,
            "package_digest": envelope.binding.package_digest,
            "tool_ref": f"tool:{skill_name}:{envelope.binding.entry_point.removeprefix(skill_name + '.')}",
            "permission_id": envelope.permission_id,
            "app_capability": envelope.app_capability,
            "_ingress_authorized_permission_id": envelope.permission_id,
            "subject_ref": envelope.principal.subject.ref(),
            "holder_ref": envelope.principal.holder_ref,
            "session_ref": envelope.principal.session_ref,
            "webspace_id": identity.webspace_id,
            "invocation_id": envelope.invocation_id,
            "provider_kind": envelope.binding.provider_kind,
            "provider_application_id": envelope.binding.provider_application_id,
            "provider_release_digest": envelope.binding.provider_release_digest,
            "provider_runtime_root_ref": envelope.binding.provider.runtime_root_ref,
        }
    return dict(value) if value is not None else None


def bind_application(value: Mapping[str, Any]) -> None:
    from .invocation import current_envelope

    if current_envelope() is not None:
        # An admitted invocation cannot be rebound to a second Application by
        # a downstream compatibility adapter.
        raise RuntimeError("Application identity is already admitted")
    _APPLICATION.set(dict(value))


def clear_application() -> None:
    _APPLICATION.set(None)


__all__ = ["bind_application", "clear_application", "current_application"]
