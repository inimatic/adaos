"""Bounded public component facts from a verified Application release."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from adaos.domain.application import ApplicationRelease
from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS


PUBLIC_COMPONENT_REF_PATTERN = r"^(skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
_COMPONENT_REF = re.compile(PUBLIC_COMPONENT_REF_PATTERN)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_COMPONENT_FIELDS = {"component_ref", "package_digest", "exposure", "lifecycle"}


def public_component_summary(release: ApplicationRelease) -> dict[str, Any] | None:
    composition = release.project_release.composition_lock
    if composition is None:
        return None
    members = [member for member in composition.members if member.exposure == "application"]
    return {
        "items": [{
            "component_ref": member.ref,
            "package_digest": member.package_digest,
            "exposure": member.exposure,
            "lifecycle": member.lifecycle,
        } for member in members[:MAX_REGISTRY_PAGE_ITEMS]],
        "count": len(members),
    }


def valid_public_component_summary(value: Any) -> bool:
    if not isinstance(value, Mapping) or set(value) != {"items", "count"}:
        return False
    count, items = value["count"], value["items"]
    if (type(count) is not int or count < 0 or not isinstance(items, list)
            or len(items) != min(count, MAX_REGISTRY_PAGE_ITEMS)):
        return False
    refs: list[str] = []
    for item in items:
        if not isinstance(item, Mapping) or set(item) != _COMPONENT_FIELDS:
            return False
        ref, digest = item["component_ref"], item["package_digest"]
        if (not isinstance(ref, str) or not _COMPONENT_REF.fullmatch(ref)
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                or item["exposure"] != "application" or item["lifecycle"] not in ("bound", "shared")):
            return False
        refs.append(ref)
    return refs == sorted(set(refs))


def public_component_summary_matches_packages(summary: Mapping[str, Any], packages: Any) -> bool:
    """Bind each disclosed component to its package in the signed release."""
    if not isinstance(packages, list) or summary["count"] > len(packages):
        return False
    digests: dict[str, str] = {}
    for package in packages:
        if not isinstance(package, Mapping):
            return False
        ref, digest = package.get("component_ref"), package.get("digest")
        if not isinstance(ref, str) or not isinstance(digest, str) or ref in digests:
            return False
        digests[ref] = digest
    return all(digests.get(item["component_ref"]) == item["package_digest"] for item in summary["items"])
