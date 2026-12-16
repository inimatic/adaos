"""Typed copy from an existing selected record, not a new record or effect."""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping


RECORD_COPY_MODE = "selected_record_v1"
_FIELD_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")


def record_copy_profile(brief):
    context = (brief or {}).get("interface_context") or {}
    design = context.get("design_candidate") or {}
    return (context.get("authority") == "admitted_prototype_design" and bool(design.get("view_plan"))
            and design.get("record_copy_mode") == RECORD_COPY_MODE)


def validate_record_copy_candidate(candidate, brief):
    if record_copy_profile(brief):
        return
    if (any(isinstance(row, Mapping) and row.get("record_title") is not None
            and (row.get("role") != "details" or row.get("detail_presentation") not in {"reading", "status"})
            for row in candidate.get("views") or [])
            or any(isinstance(row, Mapping) and "presentation_label" in row for row in candidate.get("commands") or [])):
        from .semantic_prototype import SemanticPrototypeValidationError
        raise SemanticPrototypeValidationError([{"code":"semantic.record_copy_profile_not_admitted","path":"$.views",
            "detail":"Selected-record copy and source-command presentation translations require their explicit fresh authoring profile",
            "semantic_refs":[]}])


def record_title_findings(document):
    """Resolve exactly one visible scalar in the same selected Details view."""
    from .semantic_activity import message_placeholders_match
    findings = []
    resources = {row["id"]: row for row in document.get("resources") or []}
    related_fields = {(row["from_resource_ref"], row["from_field_ref"]) for row in document.get("relationships") or []}
    views = document.get("views") or []
    for index, view in enumerate(views):
        message = view.get("record_title")
        if not message:
            continue
        ref = "view:"+view["id"]
        path = f"$.views[{index}].record_title"
        def report(detail, at=path, refs=()):
            findings.append({"code":"semantic.record_title_invalid","path":at,
                             "detail":detail,"semantic_refs":[ref,*refs]})
        if (view.get("role") != "details" or view.get("surface", "inline") != "inline"
                or view.get("resource_ref") not in resources):
            report("Selected-record copy belongs only to an inline Details view of an existing resource")
            continue
        # The compiler's ordinary selected-record query must have a real
        # selectable collection. A fresh title may not create a cursor/read.
        collection = [row for row in views if row.get("resource_ref") == view["resource_ref"] and row.get("role") == "collection"
                      and (row.get("selection") or {}).get("mode") == "single"]
        if not collection:
            report("Contextual Details title requires an existing single-record selection")
        if message.get("key") != f"view.{view['id']}.record_title":
            report("Record message needs the stable exact view copy key")
        locales = {locale for locale in ("en","ru") if locale in view["title"]}
        if set(message["translations"]) != locales or not message_placeholders_match(message["translations"], message["parameters"]):
            report("Each localized record message must use exactly its uniquely declared named parameters")
        fields = {row["id"]:row for row in resources[view["resource_ref"]]["fields"]}
        for ordinal, parameter in enumerate(message["parameters"]):
            identity = parameter["field_ref"]
            field = fields.get(identity)
            if (identity not in view["field_refs"] or not field or field["value_type"] != "short_text"
                    or field.get("visible_when") or (view["resource_ref"], identity) in related_fields
                    or not _FIELD_PATH.fullmatch(identity) or identity in {"__proto__","constructor","prototype"}):
                report("Record copy parameter needs an existing visible, path-safe short-text field of the same selected resource, not a hidden/related or computed value",
                       f"{path}.parameters[{ordinal}].field_ref", ("field:"+identity,))
    return findings


def compile_record_titles(document, webui, source_map, dictionaries, *, localize):
    """Lower only presentation, reusing the exact original recordQuery."""
    from .workflow import BuilderWorkflowError
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {row["id"]:row for row in page["widgets"]}
    for view in document["views"]:
        if not (message := view.get("record_title")):
            continue
        widget = widgets.get(view["id"]) or {}
        source = widget.get("dataSource") or {}
        selected = (source.get("query") or {}).get("filters", {}).get("id")
        if widget.get("type") != "item.details" or source.get("kind") != "resourceQuery" or not isinstance(selected,str) or not selected.startswith("$state."):
            raise BuilderWorkflowError("Contextual record title has no existing exact selected-record realization")
        _, spec = localize({"key":message["key"], **message["translations"]}, dictionaries)
        spec["translations"] = copy.deepcopy(message["translations"])
        fallback = {"translations": {locale:{"en":"Not observed","ru":"Нет наблюдения"}[locale]
                                      for locale in message["translations"]}}
        spec["dataParams"] = {row["name"]:{"source":"record","path":row["field_ref"],"fallback":copy.deepcopy(fallback)}
                              for row in message["parameters"]}
        # The generic view label is still authored and retained; this one
        # display slot is an exact contextual projection. No query/initial
        # state/command changes and no fixture value appears in the template.
        widget["title_i18n"] = spec
        path = "ui.application.desktop.pageSchema.widgets.@"+view["id"]+".title_i18n"
        source_map.setdefault("view:"+view["id"],[]).append(path)
        for row in message["parameters"]:
            source_map.setdefault("field:"+row["field_ref"],[]).append(path+".dataParams."+row["name"])


def record_title_sources(document):
    return [{"owner_ref":"view:"+view["id"],"path":"$.views.@"+view["id"]+".record_title",
             "parameters":[{**copy.deepcopy(row),"binding_mode":"record","resource_ref":view["resource_ref"]}
                           for row in view["record_title"]["parameters"]]}
            for view in document.get("views") or [] if view.get("record_title")]
