"""Public typed access to the current skill's Resource Workbench records."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.core import SdkRuntimeNotInitialized
from adaos.sdk.data.context import get_current_skill
from adaos.services.resources.read_authority import ResourceReadAuthority
from adaos.services.resources.workbench import ResourceWorkbenchService


def _identity() -> tuple[str, dict[str, str]]:
    current = get_current_skill()
    skill_name = str(getattr(current, "name", "") or "").strip()
    if not skill_name:
        raise SdkRuntimeNotInitialized("sdk.resources", "current skill is not set")
    return skill_name, {"id": f"skill:{skill_name}", "role": "member"}


def _owned_type(resource_type: str) -> tuple[str, dict[str, str]]:
    skill_name, actor = _identity()
    token = str(resource_type or "").strip()
    if not token.startswith(f"skill.{skill_name}."):
        raise PermissionError(f"resource_type is not owned by current skill: {token}")
    return token, actor


def _read_authority(actor: Mapping[str, str]) -> ResourceReadAuthority:
    from adaos.sdk import access
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import current_envelope
    from adaos.services.policy.lifecycle import current_lifecycle_authority

    skill_name = actor["id"].removeprefix("skill:")
    caller = current_caller()
    lifecycle = current_lifecycle_authority()
    if lifecycle is not None:
        service = SubjectRef("service", "skill_lifecycle")
        return ResourceReadAuthority.scoped_skill(skill_name, service, access.require)
    envelope = current_envelope()
    if envelope is not None:
        if caller is None or caller != envelope.principal.actor:
            raise PermissionError("resource_caller_required")
        # A legacy resource without explicit read capabilities may be used
        # inside the already admitted exact owner invocation. This is not a
        # standalone caller grant for all tools or a different component.
        # Explicit resource requirements still narrow that permission ceiling.
        return ResourceReadAuthority.scoped_skill(
            skill_name, caller, access.require, subject=envelope.principal.subject,
            default_capability=envelope.permission_id,
        )
    if caller is None:
        return ResourceReadAuthority.internal_skill(skill_name)
    return ResourceReadAuthority.scoped_skill(skill_name, caller, access.require)


def definition(resource_type: str) -> dict[str, Any] | None:
    """Observe one owned declaration under the current read authority."""

    token, actor = _owned_type(resource_type)
    return ResourceWorkbenchService().definition(token, read_authority=_read_authority(actor))


def query(
    resource_type: str,
    *,
    filters: Mapping[str, Any] | None = None,
    search: str = "",
    sort: Sequence[Any] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Query one owned resource with current declared read admission.

    The Core-bound actor and subject are not supplied by the caller. Legacy
    internal skill reads have no user-grant claim; declared caller capabilities
    require verified authority. Scoped row/field policies are not supported.
    """

    token, actor = _owned_type(resource_type)
    request: dict[str, Any] = {
        "schema": "adaos.resource.query.v1",
        "resource_type": token,
        "filters": dict(filters or {}),
        "search": str(search or ""),
        "sort": list(sort or []),
        "actor": actor,
    }
    if limit is not None:
        request["limit"] = int(limit)
    return ResourceWorkbenchService().query(request, read_authority=_read_authority(actor))


def operate(
    resource_type: str,
    operation_id: str,
    *,
    record_id: str = "",
    payload: Mapping[str, Any] | None = None,
    expected_revision: int | str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Invoke one declared operation for a current-skill resource."""

    token, actor = _owned_type(resource_type)
    request: dict[str, Any] = {
        "schema": "adaos.resource.operation.v1",
        "resource_type": token,
        "operation_id": str(operation_id or "").strip(),
        "record_id": str(record_id or "").strip(),
        "payload": dict(payload or {}),
        "actor": actor,
    }
    if expected_revision is not None:
        request["expected_revision"] = expected_revision
    if idempotency_key:
        request["idempotency_key"] = str(idempotency_key)
    return ResourceWorkbenchService().operate(request)


__all__ = ["definition", "operate", "query"]
