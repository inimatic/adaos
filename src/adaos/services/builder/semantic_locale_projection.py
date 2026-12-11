"""Project exact retained semantic locale sidecars into existing display refs.

The authored WebUI and its source digest remain immutable. Only the runtime
presentation copy gets the existing typed i18nTextSpec translations. Literal
fixture/owner data, selection, commands and resource identity are untouched.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

_MAX_DICTIONARY_BYTES = 1024 * 1024
_LOCALES = ("en", "ru")
_DISPLAY_SPEC_FIELDS = {"key", "fallback", "params", "translations", "dataParams"}
_INERT_BRANCHES = {"dataSource", "actions", "initialState", "params", "dataParams", "dictionary"}


def read_semantic_locale_dictionaries(root: Path) -> dict[str, dict[str, str]]:
    """Read only the packaged/owned compiler's fixed locale sidecars.

    Do not use this for an immutable historical Preview: its exact retained
    publication supplies its dictionary, never the mutable current DEV files.
    """
    source = Path(root).resolve()
    directory = source / "assets" / "i18n"
    result = {}
    if not directory.resolve().is_relative_to(source):
        return result
    for locale in _LOCALES:
        path = directory / f"{locale}.json"
        try:
            if (path.is_symlink() or not path.resolve().is_relative_to(source)
                    or not path.is_file() or path.stat().st_size > _MAX_DICTIONARY_BYTES):
                continue
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and all(isinstance(key, str) and isinstance(text, str) for key, text in value.items()):
            result[locale] = value
    return result


def apply_display_localizations(value: Any, dictionaries: Mapping[str, Mapping[str, str]]) -> None:
    """Enrich a detached JSON presentation, in place, only at typed text refs."""
    if not isinstance(dictionaries, Mapping):
        return
    if isinstance(value, list):
        for child in value:
            apply_display_localizations(child, dictionaries)
    elif isinstance(value, dict):
        for field, child in value.items():
            if field in _INERT_BRANCHES:
                continue
            if (field.endswith("_i18n") and isinstance(child, dict)
                    and set(child) <= _DISPLAY_SPEC_FIELDS and isinstance(child.get("key"), str)):
                key = child["key"]
                inline = child.get("translations")
                translations = dict(inline) if isinstance(inline, Mapping) else {}
                for locale in _LOCALES:
                    dictionary = dictionaries.get(locale)
                    text = dictionary.get(key) if isinstance(dictionary, Mapping) else None
                    if isinstance(text, str) and text.strip():
                        translations.setdefault(locale, text)
                if translations:
                    child["translations"] = translations
                continue
            apply_display_localizations(child, dictionaries)
