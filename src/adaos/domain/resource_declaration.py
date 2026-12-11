"""Private exact local resource declarations selected by an immutable package.

The binding is prepared at the existing lifecycle owner boundary and retained
in the resolved runtime manifest. It does not carry business records, grants,
or a second resource registry.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
import re
from typing import Any, Mapping


RESOURCE_DECLARATION_BINDING_SCHEMA = "adaos.resource.local_declaration_binding.v1"


def _digest(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


@dataclass(frozen=True, slots=True)
class LocalResourceDeclaration:
    resource_type: str
    path: str
    declaration_digest: str
    definition_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.resource_type, str) or not self.resource_type or len(self.resource_type) > 500:
            raise ValueError("invalid local resource declaration identity")
        if not isinstance(self.path, str) or not self.path or "\\" in self.path or ":" in self.path:
            raise ValueError("invalid local resource declaration path")
        path = PurePosixPath(self.path)
        if (path.is_absolute() or ".." in path.parts or path.as_posix() != self.path
                or path.suffix.lower() != ".json" or not _digest(self.declaration_digest)
                or not _digest(self.definition_digest)):
            raise ValueError("invalid local resource declaration witness")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> LocalResourceDeclaration:
        if not isinstance(value, Mapping) or set(value) != {
            "resource_type", "path", "declaration_digest", "definition_digest",
        }:
            raise ValueError("invalid local resource declaration fields")
        return cls(**dict(value))


@dataclass(frozen=True, slots=True)
class LocalResourceDeclarationBinding:
    component_ref: str
    package_digest: str
    package_manifest_digest: str
    declarations: tuple[LocalResourceDeclaration, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.component_ref, str)
            or not self.component_ref.startswith("skill:")
            or not self.component_ref.removeprefix("skill:")
            or not _digest(self.package_digest)
            or not _digest(self.package_manifest_digest)
            or not isinstance(self.declarations, tuple)
            or any(not isinstance(item, LocalResourceDeclaration) for item in self.declarations)
        ):
            raise ValueError("invalid local resource declaration binding")
        prefix = "skill." + self.component_ref.removeprefix("skill:") + "."
        if (
            any(not item.resource_type.startswith(prefix) or item.resource_type == prefix
                for item in self.declarations)
            or len({item.resource_type for item in self.declarations}) != len(self.declarations)
            or len({item.path for item in self.declarations}) != len(self.declarations)
            or self.declarations != tuple(sorted(self.declarations, key=lambda item: item.resource_type))
        ):
            raise ValueError("ambiguous local resource declaration binding")

    def declaration(self, resource_type: str) -> LocalResourceDeclaration | None:
        return next((item for item in self.declarations if item.resource_type == resource_type), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RESOURCE_DECLARATION_BINDING_SCHEMA,
            "component_ref": self.component_ref,
            "package_digest": self.package_digest,
            "package_manifest_digest": self.package_manifest_digest,
            "declarations": [asdict(item) for item in self.declarations],
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> LocalResourceDeclarationBinding:
        if not isinstance(value, Mapping) or set(value) != {
            "schema", "component_ref", "package_digest", "package_manifest_digest", "declarations",
        } or value["schema"] != RESOURCE_DECLARATION_BINDING_SCHEMA or not isinstance(value["declarations"], list):
            raise ValueError("invalid local resource declaration binding fields")
        return cls(
            value["component_ref"], value["package_digest"], value["package_manifest_digest"],
            tuple(LocalResourceDeclaration.from_mapping(item) for item in value["declarations"]),
        )
