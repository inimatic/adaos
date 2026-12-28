"""Project exact retained semantic locale sidecars into existing display refs.

The authored WebUI and its source digest remain immutable. Only the runtime
presentation copy gets the existing typed i18nTextSpec translations. Literal
fixture/owner data, selection, commands and resource identity are untouched.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .interface_locales import INTERFACE_LOCALES

_MAX_DICTIONARY_BYTES = 1024 * 1024
_LOCALES = INTERFACE_LOCALES
_DISPLAY_SPEC_FIELDS = {"key", "fallback", "params", "translations", "dataParams"}
_INERT_BRANCHES = {"dataSource", "actions", "initialState", "params", "dataParams", "dictionary"}
_CHOICE_FIELDS = {"ui.table": "columns", "ui.list": "meta", "item.details": "fields", "collection.board": "cardFields"}
_MAX_CHOICE_LABELS = 128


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
    _apply_display_refs(value, dictionaries)
    for widget in _presentation_widgets(value):
        _project_choice_value_texts(widget, dictionaries)
        _project_confirmation_texts(widget, dictionaries)
    # In an admitted activity fixture, the compiler deliberately attaches
    # display-only i18n refs to literal sample rows/messages. Retain the raw
    # row identity and value; enrich only those exact presentation refs from
    # the retained locale sidecars. Never enter live/bound data sources.
    page = value
    for field in ("ui", "application", "desktop", "pageSchema"):
        page = page.get(field) if isinstance(page, Mapping) else None
    experience = page
    for field in ("meta", "builder", "activity_experience"):
        experience = experience.get(field) if isinstance(experience, Mapping) else None
    if isinstance(experience, Mapping) and experience.get("observation") in {"fixture", "none"}:
        from adaos.services.ui_widget_inputs import flatten_widgets
        for widget in flatten_widgets(page.get("widgets") or []):
            source = widget.get("dataSource")
            if isinstance(source, dict) and source.get("kind") == "static" and source.get("literal") is True:
                _apply_display_refs(source, dictionaries)


def _presentation_widgets(value: Any):
    """Visit only actual widgets in the known desktop/modal schemas."""
    if not isinstance(value, Mapping):
        return
    ui = value.get("ui")
    application = ui.get("application") if isinstance(ui, Mapping) else value
    if not isinstance(application, Mapping):
        return
    desktop = application.get("desktop") or {}
    pages = [desktop.get("pageSchema")] if isinstance(desktop, Mapping) else []
    modals = application.get("modals") or {}
    if isinstance(modals, Mapping):
        pages.extend(modal.get("schema", modal) for modal in modals.values() if isinstance(modal, Mapping))
    from adaos.services.ui_widget_inputs import flatten_widgets
    for page in pages:
        if not isinstance(page, Mapping):
            continue
        yield from flatten_widgets(page.get("widgets") or [])


def _project_choice_value_texts(widget: Mapping[str, Any], dictionaries: Mapping[str, Mapping[str, str]]) -> None:
    """Project only the existing choice token/fallback/prefix display texts."""
    name = _CHOICE_FIELDS.get(widget.get("type"))
    inputs = widget.get("inputs") or {}
    fields = inputs.get(name) if name and isinstance(inputs, Mapping) else None
    if not isinstance(fields, list):
        return
    for field in fields:
        if not isinstance(field, dict) or field.get("optionsDataSource"):
            continue
        prefix, labels = field.get("valueI18nPrefix"), field.get("valueLabels")
        if (not isinstance(prefix, str) or not prefix or not isinstance(labels, Mapping)
                or len(labels) > _MAX_CHOICE_LABELS):
            continue
        existing = field.get("valueLabelI18n", {})
        if not isinstance(existing, Mapping) or len(set(existing) | set(labels)) > _MAX_CHOICE_LABELS:
            continue
        projected = dict(existing)
        for token, fallback in labels.items():
            if (not isinstance(token, str) or not isinstance(fallback, str)
                    or token in {"__proto__", "constructor", "prototype"}):
                continue
            explicit = existing.get(token, {})
            if not isinstance(explicit, Mapping):
                continue
            spec = dict(explicit)
            key = spec.get("key", prefix + token)
            if not isinstance(key, str) or not key:
                continue
            locales = spec.get("translations", {})
            translations = dict(locales) if isinstance(locales, Mapping) else {}
            for locale in _LOCALES:
                dictionary = dictionaries.get(locale)
                text = dictionary.get(key) if isinstance(dictionary, Mapping) else None
                if isinstance(text, str) and text.strip():
                    translations.setdefault(locale, text)
            if translations:
                spec.setdefault("key", key)
                spec.setdefault("fallback", fallback)
                spec["translations"] = translations
                projected[token] = spec
        if projected and projected != existing:
            field["valueLabelI18n"] = projected


def _project_confirmation_texts(widget: Mapping[str, Any], dictionaries: Mapping[str, Mapping[str, str]]) -> None:
    """Keep the already required confirmation readable in the same locale.

    The enclosing action is deliberately not traversed. Only the two existing
    ActionConfirmationConfig display refs may receive retained translations;
    identity, guards, target, parameters, and required confirmation are inert.
    """
    actions = widget.get("actions")
    if not isinstance(actions, list):
        return
    for action in actions:
        confirmation = action.get("confirmation") if isinstance(action, Mapping) else None
        if not isinstance(confirmation, Mapping):
            continue
        for field in ("message_i18n", "confirmLabel_i18n"):
            spec = confirmation.get(field)
            if isinstance(spec, dict) and set(spec) <= _DISPLAY_SPEC_FIELDS and isinstance(spec.get("key"), str):
                _apply_display_refs({field: spec}, dictionaries)


def _apply_display_refs(value: Any, dictionaries: Mapping[str, Mapping[str, str]]) -> None:
    if isinstance(value, list):
        for child in value:
            _apply_display_refs(child, dictionaries)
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
            _apply_display_refs(child, dictionaries)
