"""Plan and apply one additive interface language delta."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import re

from adaos.services.builder_context import digest

from .errors import BuilderWorkflowError
from .interface_locales import INTERFACE_LOCALES, locale_code


_PARAMETER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DISPLAY_SOURCE = {"actions", "data", "dataSource", "initialState", "params", "dataParams", "dictionary"}


def semantic_text_slots(document):
    """Yield only ABI-localized objects. Arbitrary records and bindings are inert."""
    from .semantic_prototype import semantic_prototype_contract

    schema = semantic_prototype_contract(version="v2")
    localized = {"#/$defs/localizedText", "#/$defs/workspaceText", "#/$defs/workspaceOperationDescription",
                 "#/$defs/surfaceText", "#/$defs/activityText", "#/$defs/recordTitleMessage"}

    def visit(value, node, path, seen):
        if ref := node.get("$ref"):
            if ref in localized and isinstance(value, dict):
                texts = value.get("translations", value)
                if isinstance(texts, dict) and id(texts) not in seen:
                    seen.add(id(texts))
                    yield value.get("key") or "semantic:" + path, texts
                return
            target = schema
            for name in ref.removeprefix("#/").split("/"):
                target = target[name]
            yield from visit(value, target, path, seen)
            return
        for variant in ("anyOf", "allOf", "oneOf"):
            for arm in node.get(variant, ()):
                yield from visit(value, arm, path, seen)
        if isinstance(value, dict):
            for name, child in node.get("properties", {}).items():
                if name in value:
                    yield from visit(value[name], child, f"{path}.{name}", seen)
        elif isinstance(value, list) and isinstance(node.get("items"), dict):
            for index, item in enumerate(value):
                identity = item.get("id") if isinstance(item, dict) else None
                yield from visit(item, node["items"], f"{path}[{identity or index}]", seen)

    yield from visit(document, schema, "$", set())


def key_inventory(webui, dictionaries):
    """Collect actual display keys and their accepted wording for a working UI."""
    entries = {}

    def add(key, spec, fallback):
        text = {locale: messages[key] for locale, messages in dictionaries.items() if key in messages}
        inline = spec.get("translations")
        if isinstance(inline, Mapping):
            text.update({locale: value for locale, value in inline.items()
                         if locale in INTERFACE_LOCALES and isinstance(value, str) and value})
        fallback = spec.get("fallback") or fallback
        if text or (isinstance(fallback, str) and fallback):
            _add_entry(entries, key, text, fallback)

    def visit(node):
        if isinstance(node, list):
            for row in node:
                visit(row)
        elif isinstance(node, dict):
            for name, value in node.items():
                if name == "actions" and isinstance(value, list):
                    for action in value:
                        if isinstance(action, dict):
                            visit(action.get("confirmation"))
                elif name not in _DISPLAY_SOURCE:
                    if name.endswith("_i18n"):
                        spec = {"key": value} if isinstance(value, str) else value
                        if isinstance(spec, dict) and isinstance(key := spec.get("key"), str):
                            add(key, spec, node.get(name.removesuffix("_i18n")))
                    elif name == "valueI18nPrefix" and isinstance(value, str):
                        labels, specs = node.get("valueLabels"), node.get("valueLabelI18n")
                        if isinstance(labels, Mapping):
                            for token, label in labels.items():
                                spec = specs.get(token) if isinstance(specs, Mapping) else None
                                add(value + token, spec if isinstance(spec, Mapping) else {}, label)
                    else:
                        visit(value)

    visit(webui["ui"]["application"])
    return entries


def _add_entry(entries, key, texts, fallback=None):
    if not key or len(key) > 250:
        return
    entry = entries.setdefault(key, {"texts": {}, "fallback": ""})
    for locale, text in texts.items():
        if locale in entry["texts"] and entry["texts"][locale] != text:
            raise BuilderWorkflowError(f"Localization key has conflicting wording: {key}")
        entry["texts"][locale] = text
    if not entry["fallback"] and isinstance(fallback, str):
        entry["fallback"] = fallback


def document_inventory(document):
    entries = {}
    for key, slot in semantic_text_slots(document):
        _add_entry(entries, key, {locale: slot[locale] for locale in INTERFACE_LOCALES if isinstance(slot.get(locale), str)})
    return entries


def build_delta(*, project_ref, revision, source_digest, locale, inventory, attach_resource=False):
    target = locale_code(locale)
    if target is None:
        raise BuilderWorkflowError("Choose a supported interface language")
    missing = {key: value for key, value in sorted(inventory.items()) if target not in value["texts"]}
    evidence = {"schema": "adaos.builder.localization_delta.v1", "project_ref": project_ref, "revision": revision,
                "source_digest": source_digest, "locale": target, "inventory_digest": digest(inventory),
                "attach_resource": attach_resource, "missing": missing}
    return {**evidence, "delta_digest": digest(evidence), "preserved_key_count": len(inventory) - len(missing)}


def admit_translations(delta, proposal, *, expected_delta_digest):
    if delta["delta_digest"] != expected_delta_digest:
        raise BuilderWorkflowError("The interface or its wording changed. Reopen the localization delta")
    if not isinstance(proposal, Mapping) or set(proposal) != set(delta["missing"]):
        raise BuilderWorkflowError("Supply exactly the missing keys in the reviewed localization delta")
    translations = {}
    for key, text in proposal.items():
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise BuilderWorkflowError(f"Invalid translation for {key}")
        expected = delta["missing"][key]
        original = expected["texts"].get("en") or next(iter(expected["texts"].values()), expected["fallback"])
        if set(_PARAMETER.findall(text)) != set(_PARAMETER.findall(original)):
            raise BuilderWorkflowError(f"The translation changes the named parameters of {key}")
        translations[key] = text
    return translations


def insert_graph_translations(document, locale, translations):
    candidate = deepcopy(document)
    for key, slot in semantic_text_slots(candidate):
        if key in translations and locale not in slot:
            slot[locale] = translations[key]
    return candidate
