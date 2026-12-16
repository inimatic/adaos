"""Trusted local caller profiles for the existing Resource Workbench."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from adaos.domain.personalization_access import SubjectRef
from adaos.domain.resource_declaration import LocalResourceDeclarationBinding


@dataclass(frozen=True, slots=True)
class ResourceReadAuthority:
    """Internal ingress binding, never deserialized from a resource request.

    Node-owner control and current-skill caller admission are distinct
    profiles. Legacy skill-owned internal work has no user/access claim.
    The historical type name is retained; read and command decisions use
    the same verified caller/subject binding, not interchangeable grants.
    """
    profile: Literal["verified_node_owner", "verified_skill_scope", "skill_internal"]
    actor: SubjectRef
    subject: SubjectRef
    skill_name: str | None = None
    require_capability: Callable[[str], Any] | None = field(default=None, repr=False, compare=False)
    default_capability: str | None = None
    recheck_capability: Callable[[str], Any] | None = field(default=None, repr=False, compare=False)
    declaration_binding: LocalResourceDeclarationBinding | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.actor, SubjectRef) or not isinstance(self.subject, SubjectRef):
            raise ValueError("typed resource read actor and subject required")
        if self.profile == "verified_node_owner":
            if (self.actor != self.subject or self.skill_name is not None or self.require_capability is not None
                    or self.default_capability is not None or self.recheck_capability is not None):
                raise ValueError("invalid owner read authority")
        elif self.profile == "verified_skill_scope":
            if (not self.skill_name or not callable(self.require_capability)
                    or not isinstance(self.default_capability, str) or not self.default_capability.strip()
                    or (self.recheck_capability is not None and not callable(self.recheck_capability))):
                raise ValueError("invalid scoped skill read authority")
        elif self.profile == "skill_internal":
            if (not self.skill_name or self.actor != SubjectRef("skill", self.skill_name)
                    or self.actor != self.subject or self.require_capability is not None
                    or self.default_capability is not None or self.recheck_capability is not None):
                raise ValueError("invalid internal skill read authority")
        else:
            raise ValueError("unsupported resource read authority profile")
        if self.declaration_binding is not None and (
            self.profile != "verified_skill_scope"
            or not isinstance(self.declaration_binding, LocalResourceDeclarationBinding)
            or self.declaration_binding.component_ref != f"skill:{self.skill_name}"
        ):
            raise ValueError("invalid exact resource declaration binding")

    @classmethod
    def node_owner(cls, caller: SubjectRef) -> ResourceReadAuthority:
        return cls("verified_node_owner", caller, caller)

    @classmethod
    def scoped_skill(cls, skill_name: str, actor: SubjectRef, require: Callable[[str], Any], *,
                     subject: SubjectRef | None = None, default_capability: str = "workspace.read",
                     recheck: Callable[[str], Any] | None = None,
                     declaration_binding: LocalResourceDeclarationBinding | None = None) -> ResourceReadAuthority:
        return cls("verified_skill_scope", actor, subject or actor, skill_name, require, default_capability,
                   recheck, declaration_binding)

    @classmethod
    def internal_skill(cls, skill_name: str) -> ResourceReadAuthority:
        skill = SubjectRef("skill", skill_name)
        return cls("skill_internal", skill, skill, skill_name)

    def request_identity(self) -> dict[str, dict[str, str]]:
        return {"actor": {"id": self.actor.ref(), "role": "owner" if self.profile == "verified_node_owner" else "member"},
                "subject": {"id": self.subject.ref(), "kind": self.subject.kind}}

    def operation_identity(self) -> dict[str, dict[str, str]]:
        # An internal skill retains its historical no-caller intent identity.
        # Changing that identity would make an existing receipt replayable as
        # a second business effect after this upgrade.
        if self.profile == "skill_internal":
            return self.legacy_skill_operation_identity()
        return self.request_identity()

    def legacy_skill_operation_identity(self) -> dict[str, dict[str, str]]:
        if not self.skill_name:
            raise ValueError("resource skill identity required")
        return {"actor": {"id": f"skill:{self.skill_name}", "role": "member"}, "subject": {}}


def invocation_resource_authority(skill_name: str) -> ResourceReadAuthority:
    """Use the verified caller and exact executor's declaration for its own resources."""
    from adaos.sdk import access
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import current_accepted_executor_facts, current_envelope

    envelope = current_envelope()
    caller = current_caller()
    if envelope is None or caller is None or caller != envelope.principal.actor:
        raise PermissionError("resource_caller_required")
    if envelope.binding.component_ref != f"skill:{skill_name}":
        raise PermissionError("resource_owner_scope_mismatch")
    facts = current_accepted_executor_facts()
    return ResourceReadAuthority.scoped_skill(
        skill_name, caller, access.require, subject=envelope.principal.subject,
        default_capability=envelope.permission_id, recheck=access._recheck_current,
        declaration_binding=facts.resource_declaration_binding if facts is not None else None,
    )
