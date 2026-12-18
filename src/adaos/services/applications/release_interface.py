"""Prepared, exact release declarations for the private Application registry.

This is a derived observation of the sealed ProjectRelease and Application
release record. It is neither a new release format nor an admission decision.
In particular a mutable Application/DEV definition cannot supply declarations
for an immutable release.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from adaos.domain.application import ApplicationRelease
from adaos.domain.application_access import canonical_payload_digest
from adaos.domain.artifact_release import ProjectRelease
from .presentation import home_pin_entrypoint


RELEASE_INTERFACE_COMPILER_VERSION = 6
RELEASE_INTERFACE_SCHEMA = "adaos.application.prepared_release_interface.v1"
_LAUNCHER_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


def is_launcher_ref(value: str) -> bool:
    """A declared logical launcher id, distinct from a component address."""
    return isinstance(value, str) and _LAUNCHER_REF.fullmatch(value) is not None


def declared_release_entrypoints(
    project: ProjectRelease,
) -> tuple[str, tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Read declared entrypoints from the frozen composition, never DEV.

    Historical releases without a declaration retain an explicitly marked
    compatibility profile. Malformed declarations are not equivalent to an
    absent declaration, and cannot be broadened to all delivered components.
    """
    lock = getattr(project, "composition_lock", None)
    if lock is None:
        return "legacy", (), ("release_entrypoints_not_declared",)
    return _declared_entrypoints(lock.entrypoints, (member.ref for member in lock.members))


def _declared_entrypoints(
    entrypoints: Iterable[Mapping[str, Any]], member_refs: Iterable[str],
) -> tuple[str, tuple[dict[str, Any], ...], tuple[str, ...]]:
    if not entrypoints:
        return "legacy", (), ("release_entrypoints_not_declared",)
    members = set(member_refs)
    entries: list[dict[str, Any]] = []
    issues: set[str] = set()
    seen: set[str] = set()
    for item in entrypoints:
        if not isinstance(item, Mapping):
            issues.add("invalid_release_entrypoint")
            continue
        entry_id = str(item.get("id") or item.get("entrypoint_id") or "").strip()
        ref = str(item.get("presentation") or item.get("presentation_ref") or "").strip()
        if not entry_id or not ref:
            issues.add("invalid_release_entrypoint")
            continue
        if entry_id in seen:
            issues.add("duplicate_release_entrypoint")
            continue
        seen.add(entry_id)
        # Scenario/component addresses must belong to the frozen
        # composition. The existing modal Application format also declares
        # a bare launcher ID (e.g. slideshow_skill_app). Its declaration is
        # exact, but its component/operation binding still requires proof
        # from the selected immutable package's actual WebUI launcher.
        # Accepting that ID does not declare ownership of any other skill.
        if ref not in members and not is_launcher_ref(ref):
            issues.add("entrypoint_not_in_release_composition")
            continue
        entries.append({
            "entrypoint_id": entry_id,
            "presentation_ref": ref,
            "default": item.get("default") is True,
        })
    return (
        "invalid" if issues else "exact",
        # Preserve the sealed lock's canonical entrypoint order. The
        # existing primary selector uses it when no default is named.
        tuple(entries),
        tuple(sorted(issues)),
    )


def _home_presentation(
    status: str, entrypoints: Iterable[Mapping[str, Any]], scenario_components: Iterable[str],
) -> dict[str, Any]:
    entries = tuple(entrypoints)
    primary = home_pin_entrypoint(entries) if status == "exact" else None
    aliases: list[str] = []
    if primary is not None:
        ref = primary["presentation_ref"]
        if not ref.startswith("scenario:") or ref in scenario_components:
            aliases = list(dict.fromkeys([ref, *(entry["presentation_ref"] for entry in entries)]))
    return {"status": status, "aliases": aliases}


def release_home_presentation(project: Mapping[str, Any]) -> dict[str, Any]:
    """Read compact Home facts from an exact raw ProjectRelease record."""
    composition = project.get("composition_lock")
    if not isinstance(composition, Mapping):
        return _home_presentation("legacy", (), ())
    entries = composition.get("entrypoints") or ()
    status, entrypoints, _ = _declared_entrypoints(entries, (
        member["ref"] for member in composition.get("members") or ()
        if isinstance(member, Mapping) and isinstance(member.get("ref"), str)
    ))
    return _home_presentation(status, entrypoints, (
        f"scenario:{component.get('artifact_id')}" for component in project.get("components") or ()
        if isinstance(component, Mapping) and component.get("kind") == "scenario"
    ))


def prepared_release_summary_payload(descriptor: Mapping[str, Any]) -> dict[str, Any]:
    """Add Home declarations to the existing prepared compact release view."""
    return {
        **descriptor["release_summary"],
        "home_presentation": _home_presentation(
            descriptor["entrypoint_status"], descriptor["entrypoints"],
            descriptor["desktop_launcher"]["scenario_components"],
        ),
    }


def release_summary_payload(raw: Mapping[str, Any], *, include_home: bool = True) -> dict[str, Any]:
    """Existing compact release observation, shared by exact and prepared reads."""
    project = raw.get("project_release")
    project = project if isinstance(project, Mapping) else {}
    catalog = project.get("catalog")
    catalog = catalog if isinstance(catalog, Mapping) else {}
    icon = str(catalog.get("icon") or "").strip()
    summary = {
        "schema": "adaos.application.release_summary.v1",
        "application_id": str(raw.get("application_id") or ""),
        "publisher_ref": raw.get("publisher_ref"),
        "legacy_project_id": raw.get("legacy_project_id"),
        "version": raw.get("version") or project.get("version"),
        "release_digest": str(raw.get("release_digest") or ""),
        "lifecycle": raw.get("lifecycle"),
        "project_release": {
            "project_id": project.get("project_id"),
            "version": project.get("version"),
            "release_digest": project.get("release_digest"),
            "catalog": {"icon": icon} if icon else {},
        },
    }
    for field in ("published_at", "created_at"):
        if raw.get(field) is not None:
            summary[field] = raw[field]
    if include_home:
        summary["home_presentation"] = release_home_presentation(project)
    return summary


def prepare_release_interface(release: ApplicationRelease) -> dict[str, Any]:
    """Compile a deterministic, versioned, detached exact-release view.

    Only declared identities, contract digests and relation metadata are
    retained. No acceptance evidence payload, credentials, local path,
    effective grant or runtime route is included. Tool ABI compilation and
    CBS binding/StateSpace resolution remain separate owner work.
    """
    project = release.project_release
    lock = project.composition_lock
    source_payload = release.to_dict()
    status, entrypoints, issues = declared_release_entrypoints(project)
    members = {member.ref: member for member in lock.members} if lock else {}
    components = []
    for item in sorted(project.components, key=lambda component: component.key):
        member = members.get(item.key)
        components.append({
            "component_ref": item.key,
            "package_digest": item.digest,
            "version": item.version,
            "role": member.role if member else None,
            "exposure": member.exposure if member else None,
            "lifecycle": member.lifecycle if member else None,
            "relations": list(member.relations) if member else [],
            "origin": "declared" if member else "compatibility_component",
            "schema_locks": [value.to_dict() for value in item.schema_locks],
        })
    payload: dict[str, Any] = {
        "schema": RELEASE_INTERFACE_SCHEMA,
        "compiler_version": RELEASE_INTERFACE_COMPILER_VERSION,
        "application_id": release.application_id,
        "release_digest": release.release_digest,
        "project_release_digest": project.release_digest,
        "project_id": project.project_id,
        "version": project.version,
        "source_record_digest": canonical_payload_digest(source_payload),
        "release_summary": release_summary_payload(source_payload, include_home=False),
        # Static desktop presentation is a release declaration, not a
        # per-Webspace manifest discovery or an admission result. Keep a
        # compact fact so a cold shared Desktop need not decode the complete
        # immutable release or its contract/component closure per launcher.
        "desktop_launcher": {
            # Keep absence distinct from a title deliberately equal to the id.
            # Home can fall back to the indexed Application display name.
            "title": str((project.catalog or {}).get("title") or ""),
            "icon": str((project.catalog or {}).get("icon") or ""),
            "scenario_components": sorted(item.key for item in project.components if item.kind == "scenario"),
        },
        "composition_lock_digest": canonical_payload_digest(lock.to_dict()) if lock else None,
        "entrypoint_status": status,
        "entrypoints": list(entrypoints),
        "reason_codes": list(issues),
        "components": components,
        "dependencies": [
            {
                "component_ref": item.key,
                "version": item.version,
                "package_digest": item.package_digest,
                "version_spec": item.version_spec,
                "optional": item.optional,
                "origin": "resolved",
            }
            for item in sorted(project.resolved_dependencies, key=lambda dependency: dependency.key)
        ],
        "project_dependencies": [
            item.to_dict() for item in lock.project_dependencies
        ] if lock else [],
        "permission_profile_digest": release.permission_profile_digest,
        "required_permissions": sorted(item.permission_id for item in release.permission_profile.required),
        "optional_permissions": sorted(item.permission_id for item in release.permission_profile.optional),
        "role_model_digest": release.role_model_digest,
        "role_ids": sorted(item.role_id for item in release.application_roles),
        "schema_locks": [item.to_dict() for item in project.schema_locks],
        "migration_locks": [item.to_dict() for item in project.migration_locks],
        "setup_contract_digest": release.setup_contract_digest,
    }
    return {**payload, "descriptor_digest": canonical_payload_digest(payload)}


def valid_prepared_interface(value: Mapping[str, Any]) -> bool:
    """A derived row must retain its compiler version and exact payload digest."""
    if (
        value.get("schema") != RELEASE_INTERFACE_SCHEMA
        or value.get("compiler_version") != RELEASE_INTERFACE_COMPILER_VERSION
        or value.get("entrypoint_status") not in {"exact", "legacy", "invalid"}
    ):
        return False
    digest = value.get("descriptor_digest")
    try:
        return digest == canonical_payload_digest({
            key: item for key, item in value.items() if key != "descriptor_digest"
        })
    except (TypeError, ValueError):
        return False
