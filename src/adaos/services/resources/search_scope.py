"""Literal value search shared by local and disposable resource providers."""
from collections.abc import Callable, Iterable, Mapping, Sequence
import json
from typing import Any


def search_text(record, fields=None):
    if fields is None:
        # Preserve the historical whole-record behavior for existing queries.
        return json.dumps(record, ensure_ascii=False, sort_keys=True).lower()
    values = []
    for field in fields:
        value = record.get(field)
        if value is None:
            continue
        values.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True))
    return " ".join(values).lower()


def select_matching_records(
    records: Iterable[Any], *, filters: Iterable[tuple[str, Any]],
    filter_matches: Callable[[Mapping[str, Any], str, Any], bool],
    search: str, search_fields: Sequence[str] | None, maximum: int | None,
) -> list[dict[str, Any]]:
    """Select an owner-ordered page or the full set required by a provider sort."""
    if maximum == 0:
        return []
    filter_items = tuple(filters)
    result: list[dict[str, Any]] = []
    for item in records:
        if not isinstance(item, Mapping):
            continue
        if any(not filter_matches(item, key, expected) for key, expected in filter_items):
            continue
        record = dict(item)
        if search and search not in search_text(record, search_fields):
            continue
        result.append(record)
        if maximum is not None and len(result) >= maximum:
            break
    return result
