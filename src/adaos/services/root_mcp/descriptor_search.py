from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping, Sequence

from .registry import get_descriptor_set, list_descriptor_sets, public_registry_item
from .opaque_cursor import decode_opaque_cursor, encode_opaque_cursor


_CHILD_INDEX_DESCRIPTORS = {
    "sdk_metadata",
    "application_contracts",
    "ui_capability_catalog",
    "architecture_catalog",
    "template_catalog",
    "public_skill_registry_summary",
    "public_scenario_registry_summary",
}


def _terms(value: str | None) -> list[str]:
    return list(
        dict.fromkeys(
            token.lower()
            for token in re.findall(r"\w+", str(value or ""), flags=re.UNICODE)
            if len(token) >= 2
        )
    )[:24]


def _fingerprint(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


_SEARCH_FIELD_MASK = [
    "descriptor_id",
    "item_id",
    "kind",
    "title",
    "summary",
    "owner",
    "stability",
    "fingerprint",
    "drill_down",
    "rank",
]


def _encode_cursor(*, offset: int, query_digest: str, content_digest: str) -> str:
    return encode_opaque_cursor(
        namespace="root_mcp.descriptor_search.v1",
        offset=offset,
        query=query_digest,
        field_mask=_SEARCH_FIELD_MASK,
        content_digest=content_digest,
    )


def _decode_cursor(
    cursor: str | None, *, query_digest: str, content_digest: str
) -> int:
    return decode_opaque_cursor(
        cursor,
        namespace="root_mcp.descriptor_search.v1",
        query=query_digest,
        field_mask=_SEARCH_FIELD_MASK,
        content_digest=content_digest,
    )


def _header(
    *,
    descriptor_id: str,
    item_id: str,
    kind: str,
    title: str,
    summary: str = "",
    owner: str = "root",
    stability: str = "experimental",
    fingerprint: str | None = None,
    args: Sequence[Any] = (),
    tags: Sequence[Any] = (),
) -> dict[str, Any]:
    identity = {
        "descriptor_id": descriptor_id,
        "item_id": item_id,
        "kind": kind,
        "title": title,
        "summary": summary,
        "owner": owner,
        "stability": stability,
    }
    return {
        **identity,
        **({"args": [str(item) for item in args if str(item).strip()]} if args else {}),
        "tags": [str(item) for item in tags if str(item).strip()],
        "fingerprint": fingerprint or _fingerprint(identity),
        "drill_down": {"descriptor_id": descriptor_id, "item_id": item_id},
    }


def _catalog_header(entry: Mapping[str, Any]) -> dict[str, Any]:
    descriptor_id = str(entry.get("descriptor_id") or "")
    overview = (
        entry.get("overview") if isinstance(entry.get("overview"), Mapping) else {}
    )
    return _header(
        descriptor_id=descriptor_id,
        item_id=descriptor_id,
        kind=str(
            overview.get("kind")
            or f"descriptor.{entry.get('descriptor_class') or 'set'}"
        ),
        title=str(entry.get("title") or descriptor_id),
        summary=str(entry.get("summary") or ""),
        owner=str(overview.get("owner") or "root"),
        stability=str(entry.get("stability") or "experimental"),
        fingerprint=str(entry.get("fingerprint") or "") or None,
        tags=entry.get("tags") or (),
    )


def _payload_headers(
    descriptor_id: str, payload: Mapping[str, Any]
) -> list[dict[str, Any]]:
    if descriptor_id == "sdk_metadata":
        rows: list[dict[str, Any]] = []
        for item in payload.get("overview_rows") or []:
            if not isinstance(item, Mapping):
                continue
            drill_down = (
                item.get("drill_down")
                if isinstance(item.get("drill_down"), Mapping)
                else {}
            )
            metadata = (
                item.get("metadata")
                if isinstance(item.get("metadata"), Mapping)
                else {}
            )
            item_id = str(drill_down.get("item_id") or item.get("row_id") or "")
            if not item_id:
                continue
            rows.append(
                _header(
                    descriptor_id=descriptor_id,
                    item_id=item_id,
                    kind=str(item.get("kind") or "sdk_function"),
                    title=str(item.get("title") or item_id),
                    summary=str(item.get("summary") or ""),
                    owner=str(item.get("owner") or "adaos.sdk"),
                    stability=str(item.get("stability") or "experimental"),
                    fingerprint=str(item.get("fingerprint") or "") or None,
                    args=metadata.get("args") or (),
                )
            )
        return rows
    if descriptor_id == "application_contracts":
        return [
            _header(
                descriptor_id=descriptor_id,
                item_id=str(item.get("group_id") or ""),
                kind="application.operation_group",
                title=str(item.get("title") or item.get("group_id") or ""),
                summary=str(item.get("summary") or ""),
                owner="adaos.root.applications",
                stability="beta",
                tags=[
                    *[str(value) for value in item.get("tool_ids") or []],
                    *[str(value) for value in item.get("capabilities") or []],
                ],
            )
            for item in payload.get("operation_groups") or []
            if isinstance(item, Mapping) and str(item.get("group_id") or "").strip()
        ]
    if descriptor_id == "ui_capability_catalog":
        rows = []
        for key, fallback_kind in (
            ("layouts", "ui.layout"),
            ("components", "ui.component"),
            ("recipes", "ui.recipe"),
        ):
            for item in payload.get(key) or []:
                if not isinstance(item, Mapping):
                    continue
                item_id = str(item.get("id") or "").strip()
                if not item_id:
                    continue
                aliases = (
                    item.get("aliases")
                    if isinstance(item.get("aliases"), Mapping)
                    else {}
                )
                tags = [
                    str(alias)
                    for values in aliases.values()
                    if isinstance(values, list)
                    for alias in values
                    if str(alias).strip()
                ]
                rows.append(
                    _header(
                        descriptor_id=descriptor_id,
                        item_id=item_id,
                        kind=str(item.get("kind") or fallback_kind),
                        title=str(item.get("title") or item_id),
                        summary=str(item.get("summary") or ""),
                        owner="adaos.client",
                        stability=str(payload.get("stage") or "experimental"),
                        fingerprint=_fingerprint(item["component_contract"]) if item.get("component_contract") else None,
                        tags=tags,
                    )
                )
        return rows
    if descriptor_id == "architecture_catalog":
        return [
            _header(
                descriptor_id=descriptor_id,
                item_id=str(item.get("id") or item.get("path") or item.get("title") or ""),
                kind=str(item.get("type") or "architecture.document"),
                title=str(item.get("title") or item.get("id") or item.get("path") or ""),
                summary=str(item.get("summary") or ""),
                fingerprint=str(item.get("digest") or "") or None,
            )
            for item in (payload.get("nodes") or payload.get("pages") or [])
            if isinstance(item, Mapping)
            and str(item.get("id") or item.get("path") or item.get("title") or "").strip()
        ]
    if descriptor_id in {
        "public_skill_registry_summary",
        "public_scenario_registry_summary",
    }:
        rows = []
        for item in payload.get("items") or []:
            if not isinstance(item, Mapping):
                continue
            overview = (
                item.get("overview")
                if isinstance(item.get("overview"), Mapping)
                else {}
            )
            item_id = str(item.get("id") or overview.get("row_id") or "")
            if not item_id:
                continue
            rows.append(
                _header(
                    descriptor_id=descriptor_id,
                    item_id=item_id,
                    kind=str(
                        overview.get("kind") or payload.get("kind") or "registry.item"
                    ),
                    title=str(item.get("name") or overview.get("title") or item_id),
                    summary=str(overview.get("summary") or ""),
                    owner=str(overview.get("owner") or "workspace"),
                    stability=str(item.get("stability") or overview.get("stability") or "published"),
                    fingerprint=str(item.get("digest") or overview.get("fingerprint") or "") or None,
                    tags=item.get("capabilities") or (),
                )
            )
        return rows
    if descriptor_id == "template_catalog":
        return [
            _header(
                descriptor_id=descriptor_id,
                item_id=f"{kind}:{name}",
                kind=f"template.{kind[:-1]}",
                title=str(name),
                summary=f"AdaOS {kind[:-1]} template.",
                stability="published",
            )
            for kind in ("skills", "scenarios")
            for name in payload.get(kind) or []
            if str(name).strip()
        ]
    return []


def _score(row: Mapping[str, Any], terms: Sequence[str]) -> int:
    item_id = str(row.get("item_id") or "").lower()
    title = str(row.get("title") or "").lower()
    summary = str(row.get("summary") or "").lower()
    owner = str(row.get("owner") or "").lower()
    tags = " ".join(str(item).lower() for item in row.get("tags") or [])
    searchable = " ".join((item_id, title, summary, owner, tags))
    score = 0
    for term in terms:
        if term == item_id or term == title or term == item_id.rsplit(".", 1)[-1]:
            score += 40
        elif term in item_id or term in title:
            score += 12
        if term in tags:
            score += 6
        if term in summary:
            score += 3
        if term in owner:
            score += 2
        if term in searchable:
            score += 1
    return score


def search_descriptors(
    query: str,
    *,
    descriptor_ids: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    limit: int = 12,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Search compact authoritative headers without returning descriptor payloads."""

    text = str(query or "").strip()
    if not text:
        raise ValueError("descriptor search query is required")
    bounded_limit = max(1, min(int(limit or 12), 64))
    query_terms = _terms(text)
    catalog = list_descriptor_sets()
    available_ids = {str(item.get("descriptor_id") or "") for item in catalog}
    selected_ids = {
        str(item).strip().lower() for item in descriptor_ids or () if str(item).strip()
    }
    unknown_ids = sorted(selected_ids - available_ids)
    if unknown_ids:
        raise KeyError(unknown_ids[0])
    selected_kinds = {
        str(item).strip().lower() for item in kinds or () if str(item).strip()
    }
    query_digest = _fingerprint(
        {
            "query": text,
            "descriptor_ids": sorted(selected_ids),
            "kinds": sorted(selected_kinds),
        }
    )
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    ordinal = 0
    for entry in catalog:
        descriptor_id = str(entry.get("descriptor_id") or "")
        if selected_ids and descriptor_id not in selected_ids:
            continue
        parent = _catalog_header(entry)
        descriptor_class = str(entry.get("descriptor_class") or "").lower()
        parent_score = _score(parent, query_terms)
        if descriptor_id in _CHILD_INDEX_DESCRIPTORS and text.casefold() not in {
            descriptor_id.casefold(),
            str(parent.get("title") or "").casefold(),
        }:
            # Container vocabulary must not outrank actionable methods merely
            # because a request says "public SDK" or "skill".
            parent_score = min(parent_score, 1)
        if parent_score > 0 and (
            not selected_kinds
            or descriptor_class in selected_kinds
            or str(parent.get("kind") or "").lower() in selected_kinds
        ):
            ranked.append((parent_score, ordinal, parent))
            ordinal += 1
        if descriptor_id not in _CHILD_INDEX_DESCRIPTORS:
            continue
        try:
            descriptor = get_descriptor_set(
                descriptor_id,
                level="mini",
                query=(
                    text
                    if descriptor_id
                    in {
                        "sdk_metadata",
                        "architecture_catalog",
                        "public_skill_registry_summary",
                        "public_scenario_registry_summary",
                    }
                    else None
                ),
                # Search builds one bounded index page and paginates the compact
                # headers locally.  Fetching only the caller's page size here
                # would make every page after the first silently incomplete.
                limit=64,
            )
        except RuntimeError:
            continue
        payload = (
            descriptor.get("payload")
            if isinstance(descriptor.get("payload"), Mapping)
            else {}
        )
        for index, child in enumerate(_payload_headers(descriptor_id, payload)):
            child_kind = str(child.get("kind") or "").lower()
            if (
                selected_kinds
                and child_kind not in selected_kinds
                and descriptor_class not in selected_kinds
            ):
                continue
            child_score = _score(child, query_terms)
            if descriptor_id == "sdk_metadata":
                child_score = max(child_score, 30 - index)
            if child_score > 0:
                ranked.append((child_score, ordinal, child))
                ordinal += 1
    ranked.sort(key=lambda item: (-item[0], item[1], str(item[2].get("item_id") or "")))
    result_digest = _fingerprint(
        {
            "items": [row for _score, _ordinal, row in ranked],
            "field_mask": _SEARCH_FIELD_MASK,
        }
    )
    offset = _decode_cursor(
        cursor,
        query_digest=query_digest,
        content_digest=result_digest,
    )
    items = []
    page = ranked[offset : offset + bounded_limit]
    for rank, (_, _, row) in enumerate(page, start=offset + 1):
        compact = dict(row)
        compact.pop("tags", None)
        compact["rank"] = rank
        items.append(compact)
    return {
        "schema": "adaos.descriptor.search.v1",
        "query_digest": query_digest,
        "count": len(items),
        "total_count": len(ranked),
        "limit": bounded_limit,
        "offset": offset,
        "has_more": offset + len(items) < len(ranked),
        "next_cursor": (
            _encode_cursor(
                offset=offset + len(items),
                query_digest=query_digest,
                content_digest=result_digest,
            )
            if offset + len(items) < len(ranked)
            else None
        ),
        "digest": result_digest,
        "field_mask": _SEARCH_FIELD_MASK,
        "items": items,
    }


def get_descriptor_item(
    descriptor_id: str,
    item_id: str,
    *,
    level: str = "std",
    purpose: str = "authoring",
    consumer: str | None = None,
    expected_source_digest: str | None = None,
) -> dict[str, Any]:
    """Return one exact descriptor item selected from a search result."""

    token = str(descriptor_id or "").strip().lower()
    selected_item_id = str(item_id or "").strip()
    if not token:
        raise ValueError("descriptor_id is required")
    if not selected_item_id:
        raise ValueError("item_id is required")
    effective_level = str(level or "std").strip().lower()
    if effective_level not in {"mini", "std", "rich"}:
        effective_level = "std"
    if token == "sdk_metadata" and selected_item_id == token:
        entry = next(
            item for item in list_descriptor_sets() if item["descriptor_id"] == token
        )
        return {
            "schema": "adaos.descriptor.item.v1",
            "descriptor_id": token,
            "item_id": token,
            "level": "mini",
            "item": {
                **_catalog_header(entry),
                "discovery": {
                    "tool": "search_descriptors",
                    "descriptor_ids": [token],
                    "guidance": "Search one required capability or exact public symbol, then read its returned item_id. This is a catalog, not a method contract.",
                },
            },
        }
    descriptor = get_descriptor_set(
        token,
        level=effective_level,
        query=selected_item_id if token in {"sdk_metadata", "architecture_catalog"} else None,
        roots=[selected_item_id] if token == "architecture_catalog" else None,
        limit=64 if token == "architecture_catalog" else 8,
        purpose=purpose,
        consumer=consumer,
    )
    if selected_item_id == token:
        item: Any = descriptor
    else:
        payload = (
            descriptor.get("payload")
            if isinstance(descriptor.get("payload"), Mapping)
            else {}
        )
        if token == "sdk_metadata" and effective_level != "mini":
            item = next(
                (
                    dict(candidate)
                    for candidate in payload.get("tools") or []
                    if isinstance(candidate, Mapping)
                    and str(candidate.get("name") or candidate.get("n") or "")
                    == selected_item_id
                ),
                None,
            )
        elif token == "architecture_catalog":
            selected_node = next(
                (
                    dict(candidate)
                    for candidate in payload.get("nodes") or []
                    if isinstance(candidate, Mapping)
                    and str(candidate.get("id") or candidate.get("path") or "")
                    == selected_item_id
                ),
                None,
            )
            item = (
                {
                    **selected_node,
                    "neighborhood": {
                        "nodes": list(payload.get("nodes") or []),
                        "edges": list(payload.get("edges") or []),
                    },
                }
                if selected_node is not None
                else None
            )
        elif token == "ui_capability_catalog":
            item = next(
                (
                    dict(candidate)
                    for key in ("layouts", "components", "recipes")
                    for candidate in payload.get(key) or []
                    if isinstance(candidate, Mapping)
                    and str(candidate.get("id") or "") == selected_item_id
                ),
                None,
            )
        elif token == "application_contracts":
            item = next(
                (
                    dict(candidate)
                    for candidate in payload.get("operation_groups") or []
                    if isinstance(candidate, Mapping)
                    and str(candidate.get("group_id") or "") == selected_item_id
                ),
                None,
            )
        elif token in {
            "public_skill_registry_summary",
            "public_scenario_registry_summary",
        }:
            item = public_registry_item(
                "skills" if token == "public_skill_registry_summary" else "scenarios",
                selected_item_id,
            )
        elif token == "template_catalog" and ":" in selected_item_id:
            kind, name = selected_item_id.split(":", 1)
            item = (
                {"kind": kind[:-1], "name": name}
                if name in (payload.get(kind) or [])
                else None
            )
        else:
            item = next(
                (
                    row
                    for row in _payload_headers(token, payload)
                    if str(row.get("item_id") or "") == selected_item_id
                ),
                None,
            )
        if item is None:
            raise KeyError(selected_item_id)
    item_mapping = dict(item) if isinstance(item, Mapping) else {"value": item}
    if expected_source_digest is not None:
        observed = (item_mapping.get("component_contract") or {}).get("provenance", {}).get("source_digest")
        semantic_surface = (item_mapping.get("semantic_surface_contract") or {}).get("provenance", {}).get("source_digest")
        if token == 'sdk_metadata':
            observed = _fingerprint(item_mapping)
        if expected_source_digest not in {observed, semantic_surface}:
            selected = None
            if token == "ui_capability_catalog" and "id" in item_mapping:
                from adaos.services.ui_capabilities import catalog_item_for_workspace_source

                selected = catalog_item_for_workspace_source(item_mapping, expected_source_digest)
            if selected is None:
                raise ValueError("descriptor.contract_snapshot_incompatible")
            item = selected
            item_mapping = selected
    contract = (
        dict(item_mapping.get("contract") or {})
        if isinstance(item_mapping.get("contract"), Mapping)
        else {}
    )
    descriptor_metadata = (
        dict(descriptor.get("metadata") or {})
        if isinstance(descriptor.get("metadata"), Mapping)
        else {}
    )
    descriptor_payload = (
        dict(descriptor.get("payload") or {})
        if isinstance(descriptor.get("payload"), Mapping)
        else {}
    )
    field_mask = descriptor_payload.get("field_mask")
    item_meta = (
        dict(item_mapping.get("meta") or {})
        if isinstance(item_mapping.get("meta"), Mapping)
        else {}
    )
    action_closure = (
        dict(contract.get("action_closure") or {})
        if isinstance(contract.get("action_closure"), Mapping)
        else {}
    )
    runtime_support = (
        dict(contract.get("runtime_support") or {})
        if isinstance(contract.get("runtime_support"), Mapping)
        else {}
    )
    source_digests = {
        "item": _fingerprint(item_mapping),
        "contract": str(contract.get("digest") or "") or None,
        "input_schema": (
            _fingerprint(dict(item_mapping["input_schema"]))
            if isinstance(item_mapping.get("input_schema"), Mapping)
            else None
        ),
        "output_schema": (
            _fingerprint(dict(item_mapping["output_schema"]))
            if isinstance(item_mapping.get("output_schema"), Mapping)
            else None
        ),
        "examples": _fingerprint({"examples": item_mapping.get("examples") or []}),
        "description": _fingerprint({"description": str(item_mapping.get("description") or "")}),
        "component_declaration": (item_mapping.get("component_contract") or {}).get("provenance", {}).get("source_digest"),
    }
    if item_mapping.get("semantic_surface_contract"):
        source_digests["semantic_surface_declaration"] = item_mapping["semantic_surface_contract"]["provenance"]["source_digest"]
    receipt = {
        "schema": "adaos.descriptor.item_receipt.v1",
        "descriptor_id": token,
        "item_id": selected_item_id,
        "descriptor_etag": str(descriptor.get("etag") or "") or None,
        "selection_reason": "exact_item_id",
        "purpose": str(purpose or "authoring"),
        "consumer": str(consumer or "") or None,
        "field_mask": dict(field_mask) if isinstance(field_mask, Mapping) else field_mask,
        "source_digests": source_digests,
        "coverage": {
            "capabilities": list(contract.get("capabilities") or []),
            "action_closure": list(action_closure.get("requires") or []),
        },
        "supported_version": {
            "stability": contract.get("stability")
            or item_meta.get("stability"),
            "since": contract.get("since"),
            "runtime_support": runtime_support,
        },
        "provenance": dict(descriptor_metadata.get("provenance") or {}),
        "integrity": dict(descriptor_metadata.get("integrity") or {}),
    }
    return {
        "schema": "adaos.descriptor.item.v1",
        "descriptor_id": token,
        "item_id": selected_item_id,
        "level": effective_level,
        "item": item,
        "receipt": receipt,
    }


__all__ = ["get_descriptor_item", "search_descriptors"]
