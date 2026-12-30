"""Use the declared working WebUI as an authoring basis for presentation edits."""

from __future__ import annotations

import copy
import re
from collections import Counter

import yaml

from adaos.services.builder_context import digest

from .errors import BuilderWorkflowError
from .webui_command_graph import compile_presentation, import_commands

_NAME = r'(?:"[^"\n]+"|«[^»\n]+»|“[^”\n]+”)'
_REF = re.compile(r"(?:widget:[A-Za-z0-9_.-]+|(?:button|field):[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+)")
_MENU = re.compile(
    rf"^(?:group|combine|объедини|сгруппируй)\s+(?:the\s+)?(?:buttons\s+|кнопки\s+)?"
    rf"({_NAME})\s+(?:and|и)\s+({_NAME})\s+(?:into|in|в)\s+(?:the\s+)?"
    rf"(?:menu|(?:компактное\s+)?меню)\s+({_NAME})\s*[.!]?$", re.I,
)


def menu_request(text):
    match = _MENU.fullmatch(text.strip()) if len(text) <= 1000 else None
    return tuple(value[1:-1] for value in match.groups()) if match else None


def read_basis(service, root, *, allow_semantic_source=False):
    from .semantic_graph import _read

    path = service._file(root, "webui.json")
    if not path.is_file():
        return None
    document = _read(path)
    if not isinstance(document.get("ui"), dict):
        return None
    app = document["ui"].get("application")
    if not isinstance(app, dict):
        return None
    desktop = app.get("desktop")
    page = desktop.get("pageSchema") if isinstance(desktop, dict) else None
    if not isinstance(page, dict) or not isinstance(page.get("widgets"), list) or not page.get("id"):
        return None
    metadata = page.get("meta") or {}
    builder = metadata.get("builder", {}) if isinstance(metadata, dict) else None
    if not isinstance(builder, dict) or (builder.get("semantic_digest") and not allow_semantic_source):
        return None

    # The runtime takes a YAML UI reference before looking at the legacy JSON descriptor.
    yaml_path = (root / "scenario.yaml").resolve()
    runtime_ui = {}
    if yaml_path.is_file():
        if yaml_path.parent != root.resolve() or yaml_path.stat().st_size > 2 * 1024 * 1024:
            raise BuilderWorkflowError("Cannot verify the owned scenario manifest")
        try:
            runtime_manifest = yaml.safe_load(yaml_path.read_text(encoding="utf-8-sig"))
        except yaml.YAMLError as exc:
            raise BuilderWorkflowError("Cannot verify the owned scenario manifest") from exc
        if not isinstance(runtime_manifest, dict):
            return None
        runtime_ui = runtime_manifest.get("ui") or {}
    if not isinstance(runtime_ui, dict):
        return None
    primary = str(runtime_ui.get("manifest") or "").strip()
    if primary and (root / primary).resolve() != path:
        return None

    manifest_path = service._file(root, "scenario.json")
    manifest = _read(manifest_path) if manifest_path.is_file() else {}
    source = manifest.get("ui")
    if not primary:
        if source and source != document["ui"]:
            alternate = str(source.get("manifest") or "").strip() if isinstance(source, dict) else ""
            if not alternate or (root / alternate).resolve() != path:
                return None
        if not source and runtime_ui:
            return None
    return document, manifest if source == document["ui"] else None


def _widget_fields(webui):
    app = webui["ui"]["application"]
    roots = [app["desktop"]["pageSchema"]]
    roots.extend(value["schema"] for value in (app.get("modals") or {}).values()
                 if isinstance(value, dict) and isinstance(value.get("schema"), dict))

    def fields(rows):
        for widget in rows:
            if not isinstance(widget, dict):
                continue
            inputs = widget.get("inputs")
            source = {"ui.form": "fields", "item.details": "fields", "ui.table": "columns"}.get(widget.get("type"))
            if source and isinstance(inputs, dict) and isinstance(inputs.get(source), list) and widget.get("id"):
                for field in inputs[source]:
                    if not isinstance(field, dict) or not isinstance(field.get("label"), str):
                        continue
                    identity = field.get("id") or field.get("key")
                    if isinstance(identity, str) and identity and "$" not in field["label"]:
                        yield f"field:{widget['id']}:{identity}", field
            if isinstance(widget.get("children"), list):
                yield from fields(widget["children"])

    for root in roots:
        yield from fields(root.get("widgets") or [])


def _visible_label(control, locale, dictionaries=None):
    binding = control.get("label_i18n")
    if isinstance(binding, str):
        binding = {"key": binding}
    if binding is not None:
        if not isinstance(binding, dict) or set(binding) - {"key", "fallback", "translations"}:
            return None
        translations = binding.get("translations", {})
        if not isinstance(translations, dict):
            return None
        if isinstance(translations.get(locale), str) and translations[locale]:
            return translations[locale]
        if key := binding.get("key"):
            if dictionaries is None:
                return None
            return (dictionaries.get(locale, {}).get(key) or dictionaries.get("en", {}).get(key)
                    or binding.get("fallback") or control.get("label"))
    return control.get("label")


def label_preview(webui, request, *, locale, dictionaries=None):
    if "$" in request["text"]:
        return None
    candidate = copy.deepcopy(webui)
    language = request.get("locale") or locale
    matches = [(ref, field) for ref, field in _widget_fields(candidate)
               if _visible_label(field, language, dictionaries) == request["expected"]]
    if len(matches) != 1:
        return None
    ref, field = matches[0]
    binding = field.get("label_i18n")
    if request.get("locale") or binding is not None:
        if isinstance(binding, str):
            field["label_i18n"] = {"key": binding}
        field.setdefault("label_i18n", {}).setdefault("translations", {})[language] = request["text"]
    else:
        field["label"] = request["text"]
    return candidate, [ref]


def menu_preview(webui, names, *, locale):
    first, second, label = names
    graph = import_commands(webui)
    candidates = []
    for group in graph["groups"]:
        matches = [[node["ref"] for node in group["commands"] if _visible_label(node["control"], locale) == name]
                   for name in (first, second)]
        if all(len(items) == 1 for items in matches) and matches[0] != matches[1]:
            selected = {items[0] for items in matches}
            candidates.append((group["ref"], [node["ref"] for node in group["commands"] if node["ref"] in selected]))
    if len(candidates) != 1:
        return None
    widget_ref, refs = candidates[0]
    try:
        candidate = compile_presentation(webui, graph, menu={
            "widget_ref": widget_ref, "members": refs, "id": "menu-" + digest(refs)[7:19],
            "labels": {locale: label},
        })
    except BuilderWorkflowError:
        return None
    return candidate, [widget_ref, *refs]


def inspect_current(service, root, object_id, *, diagnostic=None):
    basis = read_basis(service, root)
    if basis is None:
        return None
    webui, _ = basis
    graph = import_commands(webui)
    from .semantic_locale_projection import read_semantic_locale_dictionaries

    dictionaries = read_semantic_locale_dictionaries(root)
    def descriptor(ref, kind, control, dependencies):
        return {"ref": ref, "kind": kind, "dependencies": dependencies, "supported_writes": [],
                "dependencies_text": ", ".join(dependencies), "writes_text": "",
                **{f"label_{locale}": str(_visible_label(control, locale, dictionaries) or "")[:240] for locale in ("en", "ru")}}

    nodes = [descriptor(node["ref"], "command", node["control"], [group["ref"]])
             for group in graph["groups"] for node in group["commands"]]
    nodes.extend(descriptor(ref, "field", field, []) for ref, field in _widget_fields(webui))
    identities = Counter(node["ref"] for node in nodes)
    refs = [node for node in nodes if identities[node["ref"]] == 1 and len(node["ref"]) <= 250
            and _REF.fullmatch(node["ref"])][:1024]
    kinds = {node["kind"] for node in refs}
    operations = (["label.set"] if "field" in kinds else []) + (["command.menu.group"] if "command" in kinds else [])
    revision = service.workflow.current_prototype_revision("scenario", object_id)
    details = {
        "status": "verified", "status_label": "Current WebUI source", "source_authority": "current_webui",
        **({"source_revision": revision} if revision else {}),
        "base_hash": graph["source_digest"], "refs": refs, "read_refs": sorted({row["ref"] for row in refs}),
        "ref_count": len(refs), "write_count": 0, "inventory_scope": "webui_actions_and_fields",
        "read_scope": "current_executable_webui", "supported_operations": operations,
        "supported_operations_text": ", ".join(operations),
    }
    if diagnostic:
        details["source_diagnostic"] = diagnostic
        details["block_detail"] = "The older graph refers to an unverified Brief. Edits use the current executable WebUI."
    return details
