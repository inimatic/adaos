"""Bounded public disclosure from one sealed Application permission profile."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from adaos.domain.application import ApplicationRelease
from adaos.domain.application_access import (
    ApplicationAccessContractError, ApplicationPermissionProfile, PLATFORM_ROLE_PRESETS, normalize_application_roles,
)
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS


PUBLIC_PROFILE_GROUPS = ("required_permissions", "optional_permissions", "application_roles")
PUBLIC_PRIVACY_LABELS = ("collected", "linked_to_user", "sent_off_device", "tracking")
_FIELDS = frozenset({*PUBLIC_PROFILE_GROUPS, "profile_digest", "role_set_digest", "sensitive_role_count", "privacy_labels"})
_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_ROLE_IMPACT_FIELDS = frozenset({
    "role_id", "assignable_to", "sensitive", "grant_count", "required_permission_count", "optional_permission_count",
})


def _bounded_ids(values: set[str]) -> dict[str, Any]:
    return {"ids": sorted(values)[:MAX_REGISTRY_PAGE_ITEMS], "count": len(values)}


def public_permission_profile_summary(release: ApplicationRelease) -> dict[str, Any] | None:
    lock = release.project_release.composition_lock
    if lock is None or lock.permission_profile is None:
        return None
    try:
        profile = ApplicationPermissionProfile.from_mapping(lock.permission_profile)
        roles = normalize_application_roles(lock.application_roles, known_permissions=profile.flat_permissions)
    except ApplicationAccessContractError:
        return None
    if profile != release.permission_profile or roles != release.application_roles:
        return None
    return {
        "profile_digest": profile.digest,
        "role_set_digest": canonical_payload_digest([role.to_dict() for role in roles]),
        "required_permissions": _bounded_ids({item.permission_id for item in profile.required}),
        "optional_permissions": _bounded_ids({item.permission_id for item in profile.optional}),
        "application_roles": _bounded_ids({role.role_id for role in roles}),
        "sensitive_role_count": sum(role.sensitive for role in roles),
        "privacy_labels": {name: bool(profile.privacy_labels.get(name) or profile.data_practices.get(name))
                           for name in PUBLIC_PRIVACY_LABELS},
    }


def _valid_group(value: Any) -> bool:
    if not isinstance(value, Mapping) or set(value) != {"ids", "count"}:
        return False
    ids, count = value["ids"], value["count"]
    return (type(count) is int and count >= 0 and isinstance(ids, list)
            and len(ids) == min(count, MAX_REGISTRY_PAGE_ITEMS)
            and all(isinstance(item, str) and _IDENTIFIER.fullmatch(item) for item in ids)
            and sorted(set(ids)) == ids)


def valid_public_permission_profile_summary(value: Any) -> bool:
    if not isinstance(value, Mapping) or set(value) != _FIELDS:
        return False
    for field in ("profile_digest", "role_set_digest"):
        digest = value[field]
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            return False
    if not all(_valid_group(value[group]) for group in PUBLIC_PROFILE_GROUPS):
        return False
    required = value["required_permissions"]["ids"]
    optional = value["optional_permissions"]["ids"]
    sensitive = value["sensitive_role_count"]
    labels = value["privacy_labels"]
    return (not set(required).intersection(optional)
            and type(sensitive) is int and 0 <= sensitive <= value["application_roles"]["count"]
            and isinstance(labels, Mapping) and set(labels) == set(PUBLIC_PRIVACY_LABELS)
            and all(type(flag) is bool for flag in labels.values()))


def public_role_impact_summary(release: ApplicationRelease, profile_summary: Mapping[str, Any]) -> dict[str, Any] | None:
    """Describe the declared scope of each public role."""
    profile = release.permission_profile
    roles = sorted(release.application_roles, key=lambda role: role.role_id)
    if profile is None or not roles:
        return None
    required = {item.permission_id for item in profile.required}
    optional = {item.permission_id for item in profile.optional}
    return {
        "role_set_digest": profile_summary["role_set_digest"],
        "count": len(roles),
        "items": [{
            "role_id": role.role_id, "assignable_to": sorted(role.assignable_to),
            "sensitive": role.sensitive, "grant_count": len(role.grants),
            "required_permission_count": len(required.intersection(role.requires_permissions)),
            "optional_permission_count": len(optional.intersection(role.requires_permissions)),
        } for role in roles[:MAX_REGISTRY_PAGE_ITEMS]],
    }


def valid_public_role_impact_summary(value: Any, profile_summary: Any) -> bool:
    if (not isinstance(value, Mapping) or set(value) != {"role_set_digest", "count", "items"}
            or not valid_public_permission_profile_summary(profile_summary)):
        return False
    roles, items = profile_summary["application_roles"], value["items"]
    if (value["role_set_digest"] != profile_summary["role_set_digest"]
            or type(value["count"]) is not int or value["count"] != roles["count"]
            or not isinstance(items, list) or len(items) != len(roles["ids"])):
        return False
    sensitive = 0
    for role_id, item in zip(roles["ids"], items, strict=True):
        if (not isinstance(item, Mapping) or set(item) != _ROLE_IMPACT_FIELDS
                or item["role_id"] != role_id or type(item["sensitive"]) is not bool
                or type(item["grant_count"]) is not int or item["grant_count"] < 1):
            return False
        for field, group in (("required_permission_count", "required_permissions"),
                             ("optional_permission_count", "optional_permissions")):
            count = item[field]
            if type(count) is not int or not 0 <= count <= profile_summary[group]["count"]:
                return False
        presets = item["assignable_to"]
        if (not isinstance(presets, list) or len(presets) > len(PLATFORM_ROLE_PRESETS)
                or any(not isinstance(preset, str) or preset not in PLATFORM_ROLE_PRESETS for preset in presets)
                or presets != sorted(set(presets))):
            return False
        sensitive += item["sensitive"]
    return sensitive <= profile_summary["sensitive_role_count"] <= sensitive + value["count"] - len(items)
