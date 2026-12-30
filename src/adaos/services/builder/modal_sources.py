"""Read the native modal presentations owned by an existing skill."""

import re
from collections.abc import Mapping

from adaos.services.builder_context import digest


_MODAL_ID = re.compile(r"[A-Za-z0-9_.-]{1,160}")


def inspect_skill_modals(webui: Mapping, *, project_ref: str) -> dict:
    """Keep legacy modal identity and declared handlers in the source digest."""
    registry = webui.get("registry") or {}
    modals = (registry.get("modals") or {}) if isinstance(registry, Mapping) else {}
    refs = []
    if isinstance(modals, Mapping):
        for modal_id, value in modals.items():
            if not isinstance(value, Mapping) or not isinstance(modal_id, str) or not _MODAL_ID.fullmatch(modal_id):
                continue
            page = value.get("schema")
            if not isinstance(page, Mapping) or not isinstance(page.get("widgets"), list):
                continue
            label = str(value.get("title") or modal_id)[:240]
            i18n = value.get("title_i18n")
            translations = i18n.get("translations") if isinstance(i18n, Mapping) else None
            translations = translations if isinstance(translations, Mapping) else {}
            refs.append({"ref": f"surface:{modal_id}", "kind": "surface",
                         "label_en": str(translations.get("en") or label)[:240],
                         "label_ru": str(translations.get("ru") or label)[:240],
                         "dependencies": [], "supported_writes": [], "dependencies_text": "", "writes_text": ""})
            if len(refs) == 1024:
                break
    return {
        "schema": "adaos.builder.semantic_inspector.v1", "project_ref": project_ref,
        "status": "verified" if refs else "source_missing",
        "status_label": "Current modal WebUI source" if refs else "No declared modal WebUI source",
        "source_authority": "current_skill_modal_webui", "base_hash": digest(webui),
        "read_scope": "declared_skill_modal_source", "inventory_scope": "skill_modal_surfaces",
        "refs": refs, "ref_count": len(refs), "read_refs": sorted(row["ref"] for row in refs),
        "transaction": None, "write_set": [], "write_count": 0, "dependency_refs": [],
        "admitted_write_refs": [], "supported_operations": [],
    }
