"""Trusted local read profiles for the existing Resource Workbench."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from adaos.domain.personalization_access import SubjectRef


@dataclass(frozen=True, slots=True)
class ResourceReadAuthority:
    """Internal ingress binding, never deserialized from a resource request.

    Node-owner control and current-skill caller admission are distinct
    profiles. Legacy skill-owned internal reads have no user/access claim.
    """
    profile: Literal["verified_node_owner", "verified_skill_scope", "skill_internal"]
    actor: SubjectRef
    subject: SubjectRef
    skill_name: str | None = None
    require_capability: Callable[[str], Any] | None = field(default=None, repr=False, compare=False)
    default_capability: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.actor, SubjectRef) or not isinstance(self.subject, SubjectRef):
            raise ValueError("typed resource read actor and subject required")
        if self.profile == "verified_node_owner":
            if (self.actor != self.subject or self.skill_name is not None or self.require_capability is not None
                    or self.default_capability is not None):
                raise ValueError("invalid owner read authority")
        elif self.profile == "verified_skill_scope":
            if (not self.skill_name or not callable(self.require_capability)
                    or not isinstance(self.default_capability, str) or not self.default_capability.strip()):
                raise ValueError("invalid scoped skill read authority")
        elif self.profile == "skill_internal":
            if (not self.skill_name or self.actor != SubjectRef("skill", self.skill_name)
                    or self.actor != self.subject or self.require_capability is not None
                    or self.default_capability is not None):
                raise ValueError("invalid internal skill read authority")
        else:
            raise ValueError("unsupported resource read authority profile")

    @classmethod
    def node_owner(cls, caller: SubjectRef) -> ResourceReadAuthority:
        return cls("verified_node_owner", caller, caller)

    @classmethod
    def scoped_skill(cls, skill_name: str, actor: SubjectRef, require: Callable[[str], Any], *,
                     subject: SubjectRef | None = None, default_capability: str = "workspace.read") -> ResourceReadAuthority:
        return cls("verified_skill_scope", actor, subject or actor, skill_name, require, default_capability)

    @classmethod
    def internal_skill(cls, skill_name: str) -> ResourceReadAuthority:
        skill = SubjectRef("skill", skill_name)
        return cls("skill_internal", skill, skill, skill_name)

    def request_identity(self) -> dict[str, dict[str, str]]:
        return {"actor": {"id": self.actor.ref(), "role": "owner" if self.profile == "verified_node_owner" else "member"},
                "subject": {"id": self.subject.ref(), "kind": self.subject.kind}}
