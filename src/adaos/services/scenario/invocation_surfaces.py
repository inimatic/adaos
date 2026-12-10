"""Small launch facts emitted by the effective Webspace resolver.

They are private owner observations, not a browser projection or ACL. A
logical launcher ID is distinct from both its rendered node-scoped ID and its
modal ID. Only a row that actually won the resolver's merge may contribute a
launch fact.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any, Mapping

from adaos.services.applications.release_interface import is_launcher_ref


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_IMMUTABLE_UI_SOURCES = {
    "active_runtime_slot", "immutable_trial_workspace", "selected_shared_application",
}
MAX_LAUNCH_SURFACES = 512


@dataclass(frozen=True, slots=True)
class MaterializedLauncher:
    presentation_ref: str
    launcher_id: str
    modal_id: str
    declared_modal_id: str
    component_ref: str
    ui_source_digest: str

    def __post_init__(self) -> None:
        if not is_launcher_ref(self.presentation_ref):
            raise ValueError("invalid logical launcher ID")
        if not self.component_ref.startswith("skill:") or not is_launcher_ref(
            self.component_ref.removeprefix("skill:")
        ):
            raise ValueError("invalid launcher component")
        if not _DIGEST.fullmatch(self.ui_source_digest):
            raise ValueError("invalid observed UI source digest")
        for item in (self.launcher_id, self.modal_id, self.declared_modal_id):
            if (
                not isinstance(item, str) or not item or len(item) > 256
                or item != item.strip() or any(ord(c) < 32 or ord(c) == 127 for c in item)
            ):
                raise ValueError("invalid rendered launch identity")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "MaterializedLauncher":
        return cls(**dict(value))

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def local_immutable_ui_source(decl: Mapping[str, Any], local_node_id: str) -> tuple[str, str] | None:
    """The actual declaration source, not metadata authored inside a widget."""
    skill = str(decl.get("skill") or "")
    node = str(decl.get("node_id") or "")
    digest = str(decl.get("ui_source_digest") or "")
    if (
        not is_launcher_ref(skill) or skill.startswith("subnet.member.")
        or not local_node_id or node != local_node_id
        or decl.get("space") == "dev"
        or decl.get("source_authority") not in _IMMUTABLE_UI_SOURCES
        or not _DIGEST.fullmatch(digest)
    ):
        return None
    return f"skill:{skill}", digest


def resolved_launch_surfaces(
    launchers: list[tuple[dict[str, Any], MaterializedLauncher]],
    final_apps: list[dict[str, Any]],
    modal_sources: Mapping[str, tuple[str, str, str]],
) -> list[dict[str, str]]:
    """Retain only actual winning launcher/Modal pairs from the same source.

    No source-tree traversal and no parsing of an authored origin/application
    metadata field. The input object identity is retained through the
    effective catalog's first-winner merge.
    """
    final_rows = {id(item) for item in final_apps}
    result: list[dict[str, str]] = []
    for rendered, surface in launchers:
        if id(rendered) not in final_rows:
            continue
        if modal_sources.get(surface.modal_id) != (
            surface.component_ref, surface.ui_source_digest, surface.declared_modal_id,
        ):
            continue
        result.append(surface.to_dict())
    # An oversized observation must not silently select an arbitrary first
    # subset of possible owners. Ordinary catalogs are far below this bound.
    return result if len(result) <= MAX_LAUNCH_SURFACES else []
