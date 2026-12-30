"""Compile admitted typed surface families into ordinary WebUI realizations.

The Workspace family currently admits *fixture-only* observations and local
inspection. No generated data record supplies an executable owner target.
"""

from __future__ import annotations

import copy
import hashlib
import math
import re
from collections.abc import Mapping
from typing import Any

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.ui_component_contracts import (load_workspace_component_contract, project_workspace_component_contract,
                                                    workspace_profile_version,WORKSPACE_INFORMATION_SURFACES)

from .workflow import BuilderWorkflowError


SURFACE_DEFINITIONS = (
    "surfaceText", "surfaceRecordId", "workspaceConversationFixture", "workspaceConversationMessage",
    "workspaceConversationProof", "workspaceOperationFixture", "workspaceOperationProgress",
    "workspaceOperationStage", "workspaceOperationProof", "workspaceInspectionFixture", "workspaceInspectionItem",
    "workspaceInspectionProof", "workspaceSummaryFixture", "workspaceSummaryProof", "workspaceMetricFixture",
    "workspaceMetricProof", "workspaceConversationSurface", "workspaceOperationSurface", "workspaceInspectionSurface",
    "workspaceSummarySurface", "workspaceMetricSurface", "workspacePreviewFixture", "workspacePreviewProof", "workspacePreviewSurface",
    "workspaceFieldStackValue", "workspaceFieldStackItem", "workspaceFieldStackFixture", "workspaceFieldStackProof",
    "workspaceFieldStackSurface", "workspaceReadOnlySummaryItem", "workspaceReadOnlySummaryFixture",
    "workspaceReadOnlySummaryProof", "workspaceReadOnlySummarySurface",
    "workspaceChartPoint", "workspaceChartFixture", "workspaceChartProof", "workspaceChartSurface",
    "workspaceResultItem", "workspaceResultFixture", "workspaceResultSurface", "workspaceDecisionFixture", "workspaceDecisionSurface",
)


def admitted_fixture_surface_refs(brief: Mapping[str, Any] | None) -> set[str]:
    from adaos.services.ui_component_contracts import admitted_workspace_surface_refs
    return admitted_workspace_surface_refs(brief)


def document_workspace_contract(document: Mapping[str, Any]) -> dict[str, Any]:
    """Editing and discovery must use the same qualified family as compilation."""
    layout = document.get("layout") or {}
    version = workspace_profile_version(
        (surface["capability_ref"] for surface in document.get("capability_surfaces", [])),
        activity=layout.get("activity") or False, composition=layout.get("workspace"),
    )
    return load_workspace_component_contract(version)


def surface_provider_profile(contract: dict[str, Any], brief: Mapping[str, Any] | None, locales: list[str],
                             *, candidate_refs: set[str] | None = None) -> None:
    admitted=admitted_fixture_surface_refs(brief)
    layout=((brief or {}).get("interface_context") or {}).get("layout") or {}
    version=workspace_profile_version(admitted | set(candidate_refs or ()),activity=layout.get("activity") or False,
                                      composition=layout.get("workspace"))
    mappings = load_workspace_component_contract(version)["surface_mappings"]
    selected = admitted | (set(candidate_refs or ()) & mappings.keys())
    definitions = contract["$defs"]
    if not selected:
        definitions["capabilitySurface"] = {"$ref": "#/$defs/sitePreviewSurface"}
        for name in SURFACE_DEFINITIONS:
            definitions.pop(name, None)
        return
    # Task-scoped provider grammar: retain only the selected family definitions
    # and their dependencies. The canonical schema is never pruned.
    selected_defs = [mappings[ref]["definition"] for ref in sorted(selected)]
    explicit_refs = ((brief or {}).get("interface_context") or {}).get("capability_refs") or []
    if not explicit_refs or "visual.sitePreview" in explicit_refs or "visual.sitePreview" in (candidate_refs or ()):
        selected_defs.insert(0, "sitePreviewSurface")
    definitions["capabilitySurface"] = {"anyOf": [{"$ref": "#/$defs/" + name} for name in selected_defs]}
    closure: set[str] = set()
    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name not in closure:
                    closure.add(name)
                    visit(definitions[name])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(definitions["capabilitySurface"])
    for name in SURFACE_DEFINITIONS:
        if name not in closure:
            definitions.pop(name, None)
    interface = (brief or {}).get("interface_context") or {}
    if interface.get("authority") == "admitted_prototype_design":
        plan = interface["design_candidate"]["surface_plan"]
        for ref in selected:
            planned = [row for row in plan if row["capability_ref"] == ref]
            if not planned:
                raise ValueError("Functional surface is outside the source-bound activity design")
            properties = definitions[mappings[ref]["definition"]]["properties"]
            properties["id"] = {"type":"string","enum":[row["id"] for row in planned]}
            properties["region_role"] = {"type":"string","enum":sorted({row["region_role"] for row in planned})}
    if "surfaceText" in definitions:
        text = definitions["surfaceText"]
        text.pop("anyOf", None)
        text["required"] = list(locales)
        text["properties"] = {locale: text["properties"][locale] for locale in locales}


def surface_fixture_findings(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings = []
    for index, surface in enumerate(document.get("capability_surfaces") or []):
        if surface.get("capability_ref") == "visual.sitePreview":
            continue
        fixture, proof = surface["fixture"], surface["proof"]
        ref = "surface:" + surface["id"]
        def report(code, detail):
            findings.append({"code": "semantic.surface_" + code, "path": f"$.capability_surfaces[{index}]",
                             "detail": detail, "semantic_refs": [ref]})
        kind = proof["kind"]
        if kind == "conversation_history":
            messages = fixture["messages"]
            ids = [item["id"] for item in messages]
            timestamps = [item["timestamp_ms"] for item in messages]
            if len(set(ids)) != len(ids) or timestamps != sorted(timestamps):
                report("history_identity_invalid", "Fixture history needs distinct message identities and ordered observed timestamps")
            if proof["message_count"] != len(messages):
                report("state_proof_mismatch", "History proof does not match the retained fixture")
        elif kind == "operation_observation":
            progress = fixture.get("progress")
            if progress and (not math.isfinite(progress["completed"]) or not math.isfinite(progress["total"])
                             or progress["completed"] > progress["total"]):
                report("progress_invalid", "Completed units must not exceed a finite positive total")
            ids = [stage["id"] for stage in fixture.get("stages", [])]
            if len(ids) != len(set(ids)):
                report("stage_identity_invalid", "Operation observation stage identities must be unique")
            if proof["status"] != fixture["status"]:
                report("state_proof_mismatch", "Operation proof must name the retained fixture status")
            if (surface["capability_ref"] == "feedback.nextDecision" and fixture["status"] == "input_required"
                    and not any(text.strip() for text in (fixture["question"] or {}).values())):
                report("decision_question_required", "An example of required input needs a visible question")
        elif kind == "inspection_selection":
            ids = [item["id"] for item in fixture["items"]]
            selected = fixture["initial_selection_ref"]
            if len(ids) != len(set(ids)) or selected is not None and selected not in ids:
                report("inspection_identity_invalid", "Inspection uses distinct record identities and an exact retained selection")
            if selected is not None and not any(item["id"] == selected and item["eligible"] for item in fixture["items"]):
                report("inspection_selection_ineligible", "Initial inspection must select an eligible retained record or be empty")
            if proof["selected_ref"] != selected or proof["item_count"] != len(ids):
                report("state_proof_mismatch", "Inspection proof must match the fixture selection and count")
        elif kind == "preview_availability":
            if proof["status"] != fixture["status"]:
                report("state_proof_mismatch", "Preview proof must match the explicitly unavailable fixture status")
        elif kind == "metric_value":
            if not math.isfinite(fixture["value"]) or proof["value"] != fixture["value"]:
                report("state_proof_mismatch", "Metric proof requires the exact finite fixture value")
        elif kind == "metric_series":
            points = fixture["points"]
            labels = [point["x"].strip() for point in points]
            observed = [point["y"] for point in points if point["y"] is not None]
            if not all(labels) or len(set(labels)) != len(labels):
                report("series_axis_invalid", "Chart slots need distinct nonempty axis labels")
            if any(not math.isfinite(value) for value in observed):
                report("series_value_invalid", "Chart observations must be finite numbers or null")
            if proof["point_count"] != len(points) or proof["observed_count"] != len(observed):
                report("state_proof_mismatch", "Chart proof must match its exact observed and missing slots")
        elif kind in {"field_stack","summary_items"}:
            rows=fixture["fields"] if kind=="field_stack" else fixture["items"]
            count=proof["field_count"] if kind=="field_stack" else proof["item_count"]
            if len({row["id"] for row in rows})!=len(rows) or count!=len(rows):
                report("state_proof_mismatch","Read-only observation needs distinct stable item identities and its exact count")
            if kind=="field_stack" and any(type(row["value"]) in {int,float} and not math.isfinite(row["value"]) for row in rows):
                report("value_invalid","Read-only observation numbers must be finite")
    from .semantic_result_viewer import result_viewer_findings

    return findings + result_viewer_findings(document)


def functional_only_profile(brief: Mapping[str, Any] | None) -> bool:
    return ((brief or {}).get("interface_context") or {}).get("functional_only") is True


def restrict_functional_only_provider(contract: dict[str, Any], brief: Mapping[str, Any] | None) -> None:
    """A reviewed surface-only design does not pay for a full CRUD grammar.

    Preserve the ordinary candidate envelope and exact requirement inventory.
    The base v2 schema/validator still owns all structural and proof checks.
    """
    if not functional_only_profile(brief):
        return
    # An explicit resource mutation requirement must not silently disappear
    # merely because the accepted presentation profile is compact.
    task = (brief or {}).get("task_contract") or {}
    if any(row.get("status") == "active" and row.get("operation") in
           {"create", "update", "assign", "transition", "delete", "archive"}
           for row in task.get("requirements", [])):
        raise BuilderWorkflowError("Functional-only fixture workspaces cannot realize admitted resource mutations")
    for name in ("resources", "views", "relationships", "commands", "representative_states"):
        contract["properties"][name] = {"type": "array", "items": {"type": "null"}, "maxItems": 0}
    definitions = contract["$defs"]
    for name in ("semanticRef", "coverageTarget"):
        schema = definitions.get(name)
        if not schema:
            continue
        if name == "coverageTarget":
            primary = schema["anyOf"][0]
            schema["anyOf"] = [primary]
            schema = primary
        kinds = schema["properties"]["kind"]
        kinds["enum"] = [kind for kind in kinds["enum"] if kind in {"surface", "group", "mode", "activity", "moment"}]
    # Closed reference reachability over the actual wire schema. Do not carry
    # data/editor/query definitions that the accepted profile cannot emit.
    reached: set[str] = set()
    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name not in definitions:
                    raise BuilderWorkflowError("Functional-only provider schema has an unresolved definition: " + name)
                if name not in reached:
                    reached.add(name)
                    visit(definitions[name])
            for key, child in value.items():
                if key != "$defs":
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(contract)
    contract["$defs"] = {name: schema for name, schema in definitions.items() if name in reached}


def _fixture_heading(title: Mapping[str, Any]) -> dict[str, Any]:
    from .interface_locales import INTERFACE_LOCALES

    return {"key": title["key"] + ".fixture", **{locale: str(title[locale]) +
        (" — демонстрационные данные" if locale == "ru" else " — fixture") for locale in INTERFACE_LOCALES if locale in title}}


def _local_token(document_id: str, surface_id: str, role: str) -> str:
    return "workspace_" + role + "_" + hashlib.sha256(f"{document_id}:{surface_id}".encode()).hexdigest()[:16]


def _render_fixture(surface, page, document_id, dictionaries, localize, *, activity_text=False):
    identity = surface["id"]
    fixture = surface["fixture"]
    capability = surface["capability_ref"]
    activity_text = activity_text or capability in WORKSPACE_INFORMATION_SURFACES or capability in {
        "visual.metricChart", "visual.resultViewer", "feedback.nextDecision",
    }
    title, title_i18n = localize(_fixture_heading(surface["title"]), dictionaries)
    base = {"id": identity, "area": surface["region_role"], "title": title, "title_i18n": title_i18n}
    key_prefix = f"surface.{identity}.fixture"
    def localized(value, key):
        return localize({"key": key_prefix + "." + key, **value}, dictionaries)[0] if value is not None else ""
    def display(value, key, field):
        if value is None:
            return {field: ""}
        fallback, spec = localize({"key": key_prefix + "." + key, **value}, dictionaries)
        return {field: fallback, **({field + "_i18n": spec} if activity_text else {})}
    def literal(value):
        return {"kind": "static", "literal": True, "value": value}
    def caption(en, ru, key):
        return localized({"en": en, "ru": ru}, key)
    if capability == "ui.chat":
        messages = [{"id": item["id"], "from": "user" if item["sender"] == "user" else "hub",
                     **display(item["text"], "message." + item["id"], "text"), "ts": item["timestamp_ms"]}
                    for item in fixture["messages"]]
        widget = {**base, "type": "ui.chat", "dataSource": literal({"messages": messages}),
            "inputs": {"multiline": True, "fillHeight": True, "syncDialogSelection": False, "draftOnly": True,
                **display({"en": "Draft only — no owner bound", "ru": "Только черновик — владелец не подключён"}, "draft", "placeholder"),
                "conversation": {"version": 1, "owner": f"fixture:{document_id}:{identity}:{fixture['conversation_id']}",
                    "label": title, "agent": {"mode": "fixed", "id": "fixture-agent", "label": localized(fixture["agent_label"], "agent")},
                    "voice": False, "history": {"mode": "manual"}}}}
        return widget, []
    if capability == "feedback.taskProgress":
        task = {"id": fixture["id"], "revision": fixture["revision"], "status": fixture["status"],
                "label": caption("Fixture", "Пример", "observation-label") + ": " + localized(fixture["label"], "operation"), "can_cancel": False}
        if fixture["message"] is not None:
            task["message"] = localized(fixture["message"], "message")
        if fixture["progress"] is not None:
            raw = fixture["progress"]
            task["progress"] = {"completed": raw["completed"], "total": raw["total"],
                **({"unit": localized(raw["unit"], "unit")} if raw["unit"] is not None else {})}
        if fixture["stages"]:
            task["stages"] = [{"id": stage["id"], "status": stage["status"], "label": localized(stage["label"], "stage." + stage["id"])} for stage in fixture["stages"]]
        return {**base, "type": capability, "dataSource": literal(task), "inputs": {}}, []
    if capability == "feedback.nextDecision":
        task = {"id": identity, "status": fixture["status"], "can_cancel": False}
        if fixture["status"] == "input_required":
            task["message"] = localized(fixture["question"], "question")
        return {**base, "type": "feedback.taskProgress", "dataSource": literal({"task": task}),
                "inputs": {"taskKey": "task"}}, []
    if capability == "visual.resultViewer":
        cursor = _local_token(document_id, identity, "result")
        if cursor in page["initialState"]:
            raise BuilderWorkflowError("Result selection cursor collides with existing page state")
        page["initialState"][cursor] = fixture["initial_selection_ref"]
        rows = [{"id": item["id"], "revision": item["revision"], "current": item["current"],
                 "disabled": not item["eligible"],
                 **display(item["title"], f"result.{item['id']}.title", "title"),
                 **display(item["status"], f"result.{item['id']}.status", "status")} for item in fixture["items"]]
        list_id, empty_id = identity + "-collection", identity + "-empty"
        collection = {"id": list_id, "type": "ui.list", "area": surface["region_role"], "slot": "header",
            "inputs": {"variant": surface["presentation"], "itemIdKey": "id", "titleKey": "title", "currentKey": "current",
                "disabledKey": "disabled", "selectedStateKey": cursor, "hideTitle": True,
                "revisionKey": "revision",
                "meta": [{"key": "status", "kind": "badge", **display({"en": "Status", "ru": "Статус"}, "status", "label")}]},
            "dataSource": literal(rows), "actions": [{"on": "select", "type": "updateState", "params": {cursor: "$event.id"}}]}
        empty = {"id": empty_id, "type": "static.markdown", "area": surface["region_role"], "slot": "body",
            "visibleIf": " && ".join(f"$state.{cursor} !== '{row['id']}'" for row in rows if not row["disabled"]) or "true",
            "dataSource": {"kind": "static", "literal": True,
                **display({"en": "Select a result to inspect.", "ru": "Выберите результат для просмотра."}, "empty", "value")}}
        return {**base, "type": "layout.group", "inputs": {"layout": "section", "gap": "sm"},
                "children": [collection, empty]}, [list_id, empty_id]
    if capability == "ui.list":
        state_key = _local_token(document_id, identity, "inspection")
        if state_key in page["initialState"]:
            raise BuilderWorkflowError("Fixture inspection cursor collides with an existing state key")
        page["initialState"][state_key] = fixture["initial_selection_ref"]
        records = []
        for item in fixture["items"]:
            row_key = "record." + item["id"]
            row = {"id": item["id"], "current": item["current"], "disabled": not item["eligible"], "reference": item["reference"],
                **{field: value for key in ("title", "subtitle", "status", "evidence")
                   for field, value in display(item[key], row_key + "." + key, key).items()}}
            records.append(row)
        list_id, details_id = identity + "-collection", identity + "-inspection"
        fields = [{"key": field, **display({"en": en, "ru": ru}, "field." + field, "label")} for field, en, ru in (
            ("title", "Result", "Результат"), ("reference", "Exact reference", "Точная ссылка"),
            ("status", "Observed state", "Наблюдаемое состояние"), ("evidence", "Evidence", "Свидетельство"))]
        children = [{"id": list_id, "type": "ui.list", "area": surface["region_role"], "slot": "body",
            "inputs": {"variant": surface["presentation"], "itemIdKey": "id", "titleKey": "title", "subtitleKey": "subtitle",
                "currentKey": "current", "disabledKey": "disabled", "selectedStateKey": state_key,
                "meta": [{"key": "status", **display({"en": "Status", "ru": "Статус"}, "status", "label"), "kind": "badge"}]},
            "dataSource": literal(records), "actions": [{"on": "select", "type": "updateState", "params": {state_key: "$event.id"}}]},
            {"id": details_id, "type": "item.details", "area": surface["region_role"], "slot": "body",
             **display(surface["details_title"], "inspection-title", "title"), "inputs": {"selectedStateKey": state_key, "selectionMatch": "exact", "fields": fields},
             "dataSource": literal({row["id"]: row for row in records})}]
        return {**base, "type": "layout.group", "inputs": {"layout": "section", "gap": "sm"}, "children": children}, [list_id, details_id]
    if capability == "static.markdown":
        content = localized(fixture["text"], "summary")
        # This is an inert textual summary, not a page/template or URL port.
        def markdown_literal(value):
            return re.sub(r"([\\`*_{}\[\]<>#!|])", r"\\\1", value)
        if activity_text:
            # The widget already renders its title. Keep only the content in
            # the literal payload, with explicit localized presentation text.
            translated = {code: markdown_literal(fixture["text"][code]) for code in ("en", "ru") if code in fixture["text"]}
            return {**base, "type": capability, "dataSource": {"kind": "static", "literal": True,
                **display(translated, "summary.body", "value")}}, []
        return {**base, "type": capability, "dataSource": literal("**" + markdown_literal(title) + "**\n\n" + markdown_literal(content))}, []
    if capability == "item.details":
        fields=[]
        values={}
        for item in fixture["fields"]:
            key="field_"+hashlib.sha256(item["id"].encode()).hexdigest()[:16]
            value=item["value"]
            if isinstance(value,Mapping):
                values.update(display(value,"field."+item["id"]+".value",key))
            else:
                values[key]=value
            fields.append({"id":item["id"],"key":key,**display(item["label"],"field."+item["id"]+".label","label"),
                **display({"en":"Not observed","ru":"Нет наблюдения"},"field.unobserved","unobservedText")})
        return {**base,"type":"item.details","inputs":{"fieldStack":True,"fields":fields},"dataSource":literal(values)},[]
    if capability == "ui.list.summary":
        records=[{"id":item["id"],**{name:value for field in ("title","subtitle","badge")
            for name,value in display(item[field],"item."+item["id"]+"."+field,field).items()}} for item in fixture["items"]]
        child=identity+"-summary"
        widget={**base,"type":"layout.group","inputs":{"layout":"section","gap":"sm"},"children":[{
            "id":child,"type":"ui.list","area":surface["region_role"],"slot":"body",
            "inputs":{"variant":"summary","itemIdKey":"id","titleKey":"title","subtitleKey":"subtitle","badgeKey":"badge",
                      "numbered":surface["numbered"],"hideTitle":True},"dataSource":literal(records)}]}
        return widget,[child]
    if capability == "visual.workspacePreview":
        return {**base,"type":capability,"inputs":{"minHeight":surface["min_height_px"]},
            "dataSource":literal({"schema":"adaos.ui.workspace_preview.v1","source_webspace_id":"fixture","status":fixture["status"]})}, []
    if capability == "visual.metricTile":
        label = localized(fixture["label"], "metric-label")
        if fixture["unit"] is not None:
            label += " · " + localized(fixture["unit"], "unit")
        return {**base, "type": capability, "dataSource": literal({"value": fixture["value"], "label": label,
            "description": caption("Demonstration data, not an owner receipt", "Демонстрационные данные, не результат владельца", "metric-disclosure")})}, []
    if capability == "visual.metricChart":
        return {**base, "type": capability, "inputs": {"connectGaps": False}, "dataSource": literal({
            **display(fixture["label"], "chart-label", "title"), "points": copy.deepcopy(fixture["points"]),
        })}, []
    raise BuilderWorkflowError(f"Unsupported fixture capability surface {capability!r}")


def compile_capability_surfaces(
    document: Mapping[str, Any],
    webui: dict[str, Any],
    source_map: dict[str, list[str]],
    dictionaries: dict[str, dict[str, str]],
    *,
    localize: Any,
) -> list[dict[str, Any]]:
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = page["widgets"]
    from adaos.services.ui_widget_inputs import flatten_widgets
    application = webui["ui"]["application"]
    existing = [*flatten_widgets(widgets), *[widget
        for modal in (application.get("modals") or {}).values()
        for widget in flatten_widgets((modal.get("schema") or {}).get("widgets") or [])]]
    widget_ids = {str(widget.get("id") or "") for widget in existing}
    checks: list[dict[str, Any]] = []
    workspace_projection = project_workspace_component_contract(document_workspace_contract(document)["version"]) if any(
        surface.get("capability_ref") != "visual.sitePreview"
        for surface in document.get("capability_surfaces") or []) else None
    legacy_surfaces = []

    for surface in document.get("capability_surfaces") or []:
        surface_id = str(surface["id"])
        if surface_id in widget_ids:
            raise BuilderWorkflowError(
                f"Capability surface id collides with compiled widget {surface_id!r}"
            )
        capability_ref = str(surface["capability_ref"])
        if capability_ref != "visual.sitePreview":
            contract = (workspace_projection or {}).get("semantic_surfaces", {}).get(capability_ref)
            if contract is None or surface.get("binding_mode") != "fixture" or surface.get("binding_contract") != contract["binding_contract"]:
                raise BuilderWorkflowError(f"Unadmitted functional surface or binding {capability_ref!r}")
            widget, children = _render_fixture(surface, page, document["document_id"], dictionaries, localize,
                                                activity_text=bool(document["layout"].get("activity")))
            ids = {surface_id, *children}
            if widget_ids & ids:
                raise BuilderWorkflowError(f"Capability surface realization collides with existing widgets: {sorted(widget_ids & ids)}")
            widgets.append(widget)
            widget_ids.update(ids)
            root = f"ui.application.desktop.pageSchema.widgets.@{surface_id}"
            source_map[f"surface:{surface_id}"] = [root] + [root + ".children.@" + child for child in children]
            checks.append({"surface_ref": surface_id, "capability_ref": capability_ref, "binding_mode": "fixture",
                "binding_contract": contract["binding_contract"], "mapping_id": contract["mapping_id"],
                "fixture_digest": canonical_payload_digest(surface["fixture"]), "proof": copy.deepcopy(surface["proof"]),
                "status": "fixture_consistent_requires_independent_browser_and_owner_proof",
                "observable_runtime_refs": copy.deepcopy(source_map[f"surface:{surface_id}"])})
            continue
        title, title_i18n = localize(surface["title"], dictionaries)
        widget = {
            "id": surface_id,
            "type": "visual.sitePreview",
            "area": str(surface["region_role"]),
            "title": title,
            "title_i18n": title_i18n,
            "inputs": {
                "siteId": str(surface["site_id"]),
                "route": str(surface["route"]),
                "minHeight": int(surface["min_height_px"]),
                "rememberViewport": bool(surface["remember_viewport"]),
            },
        }
        widgets.append(widget)
        widget_ids.add(surface_id)
        legacy_surfaces.append(copy.deepcopy(surface))
        source_map[f"surface:{surface_id}"] = [
            f"ui.application.desktop.pageSchema.widgets.@{surface_id}"
        ]

    from .semantic_result_viewer import compile_result_viewers

    compile_result_viewers(document, widgets, source_map)
    if legacy_surfaces:
        page["meta"]["builder"]["capability_surfaces"] = copy.deepcopy(
            legacy_surfaces
        )
    if checks:
        page["meta"]["builder"]["workspace_component_contract"] = workspace_projection["provenance"]
        page["meta"]["builder"]["surface_observations"] = [{key: value for key, value in row.items() if key != "observable_runtime_refs"} for row in checks]
    return checks


__all__ = ["compile_capability_surfaces"]
