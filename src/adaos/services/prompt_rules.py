from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from fnmatch import fnmatch
from functools import lru_cache
from importlib import resources
from typing import Any, Mapping, Sequence

from adaos.services.builder_domain_packs import domain_prompt_rules


_REGISTRY_PACKAGE = "adaos.services.builder"
_REGISTRY_NAME = "prompt_rule_capsules.json"


@lru_cache(maxsize=16)
def _load_prompt_rule_registry(domain_packs: tuple[str, ...]) -> dict[str, Any]:
    raw = resources.files(_REGISTRY_PACKAGE).joinpath(_REGISTRY_NAME).read_bytes()
    registry = json.loads(raw.decode("utf-8"))
    if registry.get("schema") != "adaos.builder.prompt_rule_registry.v1":
        raise ValueError("unsupported Builder prompt rule registry schema")
    if not str(registry.get("version") or "").strip():
        raise ValueError("Builder prompt rule registry version is required")
    if not str(registry.get("published_at") or "").strip():
        raise ValueError("Builder prompt rule registry published_at is required")
    if not str(registry.get("authority_ref") or "").strip():
        raise ValueError("Builder prompt rule registry authority_ref is required")
    items = [*list(registry.get("items") or []), *domain_prompt_rules(domain_packs)]
    registry["items"] = items
    if not isinstance(items, list) or not items:
        raise ValueError("Builder prompt rule registry items are required")
    ids: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("Builder prompt rule registry items must be objects")
        rule_id = str(item.get("id") or "").strip()
        rules = item.get("rules")
        if not rule_id or rule_id in ids:
            raise ValueError("Builder prompt rule ids must be non-empty and unique")
        if not isinstance(rules, list) or not all(str(rule).strip() for rule in rules):
            raise ValueError(f"Builder prompt rule {rule_id} requires non-empty rules")
        ids.add(rule_id)
    digest_input = json.dumps(registry, ensure_ascii=False, sort_keys=True).encode(
        "utf-8"
    )
    registry["digest"] = "sha256:" + hashlib.sha256(digest_input).hexdigest()
    return registry


def load_prompt_rule_registry(
    *, domain_packs: Sequence[str] | None = None
) -> dict[str, Any]:
    normalized = tuple(
        dict.fromkeys(
            str(pack_id or "").strip()
            for pack_id in domain_packs or ()
            if str(pack_id or "").strip()
        )
    )
    return deepcopy(_load_prompt_rule_registry(normalized))


def select_prompt_rules(
    *,
    target_type: str,
    evidence: str,
    facts: Mapping[str, Any] | None = None,
    domain_packs: Sequence[str] | None = None,
    required_rule_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    registry = load_prompt_rule_registry(domain_packs=domain_packs)
    selected: list[dict[str, Any]] = []
    normalized_target = str(target_type or "").strip().lower()
    normalized_evidence = str(evidence or "").lower()
    normalized_facts = dict(facts or {})
    profile = str(normalized_facts.get("profile") or "").strip().lower()
    target_paths = [
        str(value).strip().replace("\\", "/").lower()
        for value in normalized_facts.get("target_files") or []
        if str(value).strip()
    ]
    target_refs = [
        str(value).strip().lower()
        for value in normalized_facts.get("target_refs") or []
        if str(value).strip()
    ]
    facet_keys = {
        str(value).strip().lower()
        for value in normalized_facts.get("facet_keys") or []
        if str(value).strip()
    }
    fact_sets = {
        key: {
            str(value).strip().lower()
            for value in normalized_facts.get(key) or []
            if str(value).strip()
        }
        for key in (
            "concepts",
            "surface_kinds",
            "operation_kinds",
            "data_planes",
            "effects",
        )
    }
    requirements = {
        key.removeprefix("requires_")
        for key, value in normalized_facts.items()
        if key.startswith("requires_") and value is True
    }
    for raw_item in registry["items"]:
        item = deepcopy(dict(raw_item))
        required = item["id"] in required_rule_ids
        applicability = dict(item.get("applicability") or {})
        target_types = {
            str(value).strip().lower()
            for value in applicability.get("target_types") or []
            if str(value).strip()
        }
        if target_types and normalized_target not in target_types:
            continue
        markers = [
            str(value).strip().lower()
            for value in applicability.get("match_any") or []
            if str(value).strip()
        ]
        profiles = {
            str(value).strip().lower()
            for value in applicability.get("profiles") or []
            if str(value).strip()
        }
        path_globs = [
            str(value).strip().replace("\\", "/").lower()
            for value in applicability.get("target_path_globs") or []
            if str(value).strip()
        ]
        ref_prefixes = [
            str(value).strip().lower()
            for value in applicability.get("target_ref_prefixes") or []
            if str(value).strip()
        ]
        required_facets = {
            str(value).strip().lower()
            for value in applicability.get("facet_keys") or []
            if str(value).strip()
        }
        structured_matches = [
            bool(
                fact_sets[key]
                & {
                    str(value).strip().lower()
                    for value in applicability.get(key) or []
                    if str(value).strip()
                }
            )
            for key in fact_sets
        ]
        required_capabilities = {
            str(value).strip().lower()
            for value in applicability.get("requires") or []
            if str(value).strip()
        }
        # Absence in one dimension is not a negative fact in another. A known
        # profile must not suppress an independently needed human-decision rule.
        relevant = {
            "profile": profiles, "target_files": path_globs,
            "target_refs": ref_prefixes, "facet_keys": required_facets,
            **{key: applicability.get(key) or [] for key in fact_sets},
        }
        unknown_dimensions = [key for key, values in relevant.items()
                              if values and normalized_facts.get(key) is None]
        capability_unknown = any(normalized_facts.get(f"requires_{key}") is None
                                 for key in required_capabilities)
        capability_denied = bool(required_capabilities) and all(
            normalized_facts.get(f"requires_{key}") is False for key in required_capabilities
        )
        marker_matches = [marker for marker in markers if marker in normalized_evidence]
        text_fallback = bool(marker_matches) and not capability_denied and (
            bool(unknown_dimensions) or capability_unknown or not relevant_matches(applicability)
        )
        matches = [
            text_fallback,
            bool(profile and profile in profiles),
            any(
                fnmatch(path, pattern)
                for path in target_paths
                for pattern in path_globs
            ),
            any(
                ref.startswith(prefix) for ref in target_refs for prefix in ref_prefixes
            ),
            bool(facet_keys & required_facets),
            bool(requirements & required_capabilities),
            *structured_matches,
        ]
        if not required and applicability.get("always") is not True and not any(matches):
            continue
        item["registry_version"] = registry["version"]
        item["registry_digest"] = registry["digest"]
        names = ["text_fallback", "profile", "target_path", "target_ref", "facet",
                 "requirement", *fact_sets]
        item["selection_reason"] = (
            ["admitted_contract"] if required else
            ["mandatory"] if applicability.get("always") is True else
            [name for name, matched in zip(names, matches, strict=True) if matched]
        )
        item["search_hooks"] = list(dict.fromkeys([
            item["id"], *sorted(required_facets), *sorted(required_capabilities),
            *markers,
        ]))[:16]
        selected.append(item)
    missing = set(required_rule_ids) - {item["id"] for item in selected}
    if missing:
        raise ValueError(f"Admitted prompt rules are unavailable for {normalized_target}: {', '.join(sorted(missing))}")
    return selected


def relevant_matches(applicability: Mapping[str, Any]) -> bool:
    """Whether a rule has typed dimensions (as opposed to legacy text only)."""
    return any(applicability.get(key) for key in (
        "profiles", "target_path_globs", "target_ref_prefixes", "facet_keys", "requires",
        "concepts", "surface_kinds", "operation_kinds", "data_planes", "effects",
    ))


def context_capsule_request(rule: Mapping[str, Any]) -> dict[str, Any]:
    registry = load_prompt_rule_registry()
    rule_id = str(rule.get("id") or "").strip()
    registry_version = str(rule.get("registry_version") or registry["version"])
    registry_digest = str(rule.get("registry_digest") or registry["digest"])
    return {
        "kind": "procedural",
        "subject_refs": [f"prompt-rule:{rule_id}"],
        "authority_ref": registry["authority_ref"],
        "trust_class": "validated",
        "sensitivity": "internal",
        "license": "internal",
        "retention_class": "accepted_release_lineage",
        "origin": {
            "type": "core_declaration",
            "registry_schema": registry["schema"],
            "registry_version": registry_version,
        },
        "source_digests": {"prompt_rule_registry": registry_digest},
        "valid_from": registry["published_at"],
        "recorded_at": registry["published_at"],
        "summary": rule.get("title"),
        "index": list(dict(rule.get("applicability") or {}).get("match_any") or []),
        "content": {
            "rule_id": rule_id,
            "source": rule.get("source"),
            "rules": list(rule.get("rules") or []),
            "applicability": dict(rule.get("applicability") or {}),
        },
        "metadata": {
            "prompt_rule_id": rule_id,
            "registry_version": registry_version,
            "domain_pack": deepcopy(rule.get("domain_pack")),
        },
    }


__all__: Sequence[str] = (
    "context_capsule_request",
    "load_prompt_rule_registry",
    "select_prompt_rules",
)
