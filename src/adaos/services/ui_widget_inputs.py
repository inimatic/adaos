"""Strict ABI-backed inputs and bounded structural composition for WebUI."""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

INPUT_DEFINITIONS = {
    "visual.imageCompare": "imageCompareInputs",
    "visual.intervalTimeline": "intervalTimelineInputs",
    "layout.group": "groupInputs",
    "feedback.taskProgress": "taskProgressInputs",
    "visual.workspacePreview": "workspacePreviewInputs",
    "ui.list.steps": "stepsListInputs",
    "ui.list.summary": "summaryListInputs",
}


@lru_cache(maxsize=1)
def _task_record_validator():
    source = Path(__file__).resolve().parents[1] / "abi/ui.task_progress.v1.schema.json"
    return Draft202012Validator(json.loads(source.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def _workspace_preview_validator():
    source = Path(__file__).resolve().parents[1] / "abi/ui.workspace_preview.v1.schema.json"
    return Draft202012Validator(json.loads(source.read_text(encoding="utf-8")))


def static_widget_data_findings(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Check known literal records against the same ABI used by the renderer.

    State/remote bindings remain runtime observations. This preflight neither
    evaluates expressions nor manufactures values for unknown records.
    """
    findings = []

    def dynamic(value, depth=0):
        if depth > 32:
            return False
        if isinstance(value, str):
            return value.startswith('$')
        if isinstance(value, Mapping):
            return any(dynamic(child, depth+1) for child in value.values())
        if isinstance(value, list):
            return any(dynamic(child, depth+1) for child in value[:500])
        return False

    def report(path, message):
        findings.append({'code':'ui.component.data_invalid','severity':'error','path':path,
            'message':'feedback.taskProgress static data must match adaos.ui.task_progress.v1: '+message})

    def widget_paths(items, path, depth=0):
        if depth > 8 or not isinstance(items, list):
            return
        for index, item in enumerate(items[:500]):
            if isinstance(item, Mapping):
                at = f'{path}[{index}]'
                yield item, at
                if item.get('type') == 'layout.group':
                    yield from widget_paths(item.get('children'), at+'.children', depth+1)

    def read_path(value, path):
        if isinstance(value, Mapping) and isinstance(path, str) and path in value:
            return value[path]
        for part in str(path or '').split('.'):
            value = value.get(part) if isinstance(value, Mapping) else None
        return value

    def visit(value, path='$', depth=0):
        if depth > 24:
            return
        if isinstance(value, Mapping):
            for index, (widget, at) in enumerate(widget_paths(value.get('widgets'), path+'.widgets')):
                if index >= 500:
                    break
                source = widget.get('dataSource') or {}
                inputs = widget.get('inputs') or {}
                if (widget.get('type') == 'ui.list' and isinstance(inputs, Mapping) and inputs.get('variant') == 'steps'
                        and isinstance(source, Mapping) and source.get('kind') == 'static' and source.get('literal') is True):
                    rows = source.get('value')
                    if isinstance(rows, Mapping):
                        rows = read_path(rows, inputs.get('collectionKey') or 'items')
                    identities = []
                    valid = isinstance(rows, list) and 1 <= len(rows) <= 32
                    if valid:
                        for row in rows:
                            identity = read_path(row, inputs.get('itemIdKey'))
                            title = read_path(row, inputs.get('titleKey'))
                            status = read_path(row, inputs.get('statusKey'))
                            flags = [read_path(row, inputs.get(key)) for key in ('currentKey', 'completedKey', 'disabledKey')]
                            if (not isinstance(row, Mapping) or not isinstance(identity, (str, int)) or isinstance(identity, bool)
                                    or not str(identity).strip() or not isinstance(title, str) or not title.strip()
                                    or not isinstance(status, str) or any(type(flag) is not bool for flag in flags)
                                    or (flags[0] and flags[2])):
                                valid = False
                                break
                            identities.append(str(identity))
                        if valid:
                            valid = len(set(identities)) == len(rows) and sum(read_path(row, inputs['currentKey']) is True for row in rows) <= 1
                    if not valid:
                        findings.append({"code": "ui.component.data_invalid", "severity": "error",
                            "path": at + ".dataSource.value",
                            "message": "Literal steps need distinct stable identities, text and explicit boolean observation flags, with at most one eligible current step."})
                if (widget.get('type') == 'ui.list' and isinstance(inputs, Mapping) and inputs.get('variant') == 'summary'
                        and isinstance(source, Mapping) and source.get('kind') == 'static'
                        and (source.get('literal') is True or not dynamic(source.get('value')))):
                    rows = source.get('value')
                    if isinstance(rows, Mapping):
                        rows = read_path(rows, inputs.get('collectionKey') or 'items')
                    valid = isinstance(rows, list) and len(rows) <= 500
                    identities = set()
                    if valid:
                        for row in rows:
                            identity, title = read_path(row, inputs.get('itemIdKey')), read_path(row, inputs.get('titleKey'))
                            optional = [read_path(row, inputs[key]) for key in ('subtitleKey', 'badgeKey') if inputs.get(key)]
                            if (not isinstance(row, Mapping) or not isinstance(identity, (str, int)) or isinstance(identity, bool)
                                    or not str(identity).strip() or str(identity) in identities
                                    or not isinstance(title, str) or not title.strip()
                                    or any(value is not None and not isinstance(value, str) for value in optional)):
                                valid = False
                                break
                            identities.add(str(identity))
                    if not valid:
                        findings.append({"code": "ui.component.data_invalid", "severity": "error", "path": at + ".dataSource.value",
                                         "message": "Summary needs distinct stable identities and readable text, never an implicit interactive row."})
                if (widget.get('type') == 'visual.workspacePreview' and isinstance(source, Mapping)
                        and source.get('kind') == 'static'):
                    record = source.get('value')
                    if (not _workspace_preview_validator().is_valid(record)
                            or record.get('status') == 'ready'):
                        findings.append({'code': 'ui.component.data_invalid', 'severity': 'error',
                            'path': at + '.dataSource.value', 'message': 'A static workspace Preview can represent only a typed unavailable observation; ready requires an exact owner read.'})
                    continue
                if (widget.get('type') != 'feedback.taskProgress' or not isinstance(source, Mapping)
                        or source.get('kind') != 'static' or (source.get('literal') is not True and dynamic(source.get('value')))):
                    continue
                record = source.get('value')
                rows = record if isinstance(record, list) else record.get('items') if isinstance(record, Mapping) else None
                unwrapped = rows[0] if isinstance(rows, list) and len(rows) == 1 else record
                inputs = widget.get('inputs') or {}
                key = inputs.get('taskKey') if isinstance(inputs, Mapping) else None
                if key:
                    def read(root):
                        for part in str(key).split('.'):
                            root = root.get(part) if isinstance(root, Mapping) else None
                        return root
                    record = read(record)
                    if record is None:
                        record = read(unwrapped)
                else:
                    record = unwrapped
                at += '.dataSource.value'
                errors = list(_task_record_validator().iter_errors(record))
                for error in errors:
                    report(at + ''.join(f'.{part}' for part in error.path), error.message)
                if not errors:
                    progress = record.get('progress') or {}
                    if progress and progress['completed'] > progress['total']:
                        report(at+'.progress', 'completed must not exceed total')
                    stages = record.get('stages') or []
                    if len({stage['id'] for stage in stages}) != len(stages):
                        report(at+'.stages', 'stage IDs must be unique')
            for key, child in value.items():
                if key not in {'widgets','children','inputs','dataSource','prototypeFixture'}:
                    visit(child, path+'.'+key, depth+1)
        elif isinstance(value, list):
            for index, child in enumerate(value[:500]):
                visit(child, f'{path}[{index}]', depth+1)
    visit(document)
    return findings


def input_contracts() -> dict[str, Any]:
    source = Path(__file__).resolve().parents[1] / "abi/webui.v1.schema.json"
    stat = source.stat()
    return _input_contracts(str(source), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=1)
def _input_contracts(source: str, modified: int, size: int) -> dict[str, Any]:
    definitions = json.loads(Path(source).read_text(encoding="utf-8"))["$defs"]
    return project_input_contracts(definitions)


def project_input_contracts(definitions: Mapping[str, Any]) -> dict[str, Any]:
    """Keep each standalone input contract closed over its referenced ABI defs."""
    def references(value: Any):
        if isinstance(value, Mapping):
            for key, child in value.items():
                if key == "$ref" and isinstance(child, str):
                    if not child.startswith("#/$defs/"):
                        raise ValueError("Input contracts require local ABI references")
                    yield child.removeprefix("#/$defs/")
                else:
                    yield from references(child)
        elif isinstance(value, list):
            for child in value:
                yield from references(child)

    contracts = {}
    for widget, name in INPUT_DEFINITIONS.items():
        contract = copy.deepcopy(definitions[name])
        included = {}
        pending = list(references(contract))
        while pending:
            child = pending.pop()
            if child not in included:
                included[child] = copy.deepcopy(definitions[child])
                pending.extend(references(included[child]))
        if included:
            contract["$defs"] = {key: included[key] for key in sorted(included)}
        contracts[widget] = contract
    return contracts


def flatten_widgets(widgets: Any, depth: int = 0) -> list[Mapping[str, Any]]:
    if depth > 8 or not isinstance(widgets, list):
        return []
    result = []
    for widget in widgets[:500]:
        if not isinstance(widget, Mapping):
            continue
        result.append(widget)
        if widget.get("type") == "layout.group":
            result.extend(flatten_widgets(widget.get("children"), depth + 1))
    return result[:500]


def widget_input_findings(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    contracts = input_contracts()
    findings: list[dict[str, Any]] = static_widget_data_findings(document)

    def report(path: str, message: str) -> None:
        findings.append({"code": "ui.component.contract_invalid", "severity": "error", "path": path, "message": message})

    def visit(value: Any, path: str, depth: int = 0) -> None:
        if isinstance(value, Mapping):
            if "widgets" in value and isinstance(value["widgets"], list):
                ids: set[str] = set()
                count = 0

                def widget(item: Any, at: str, level: int) -> None:
                    nonlocal count
                    if not isinstance(item, Mapping):
                        return
                    count += 1
                    if count > 500:
                        if count == 501:
                            report(at, "Composition is limited to 8 nested groups and 500 widgets per surface.")
                        return
                    if level > 8:
                        report(at, "Composition is limited to 8 nested groups and 500 widgets per surface.")
                        return
                    identity = item.get("id")
                    if isinstance(identity, str):
                        if identity in ids:
                            report(at + ".id", "Widget ids must be unique across the complete surface, including groups.")
                        ids.add(identity)
                    inputs = item.get("inputs") or {}
                    list_variant = inputs.get("variant") if item.get("type") == "ui.list" and isinstance(inputs, Mapping) else None
                    is_steps = list_variant == "steps"
                    is_summary = list_variant == "summary"
                    contract = contracts.get("ui.list." + list_variant if is_steps or is_summary else item.get("type"))
                    if contract:
                        for error in Draft202012Validator(contract).iter_errors(item.get("inputs", {})):
                            report(at + ".inputs" + "".join(f".{part}" for part in error.path), error.message)
                    if item.get("type") == "visual.workspacePreview" and isinstance(inputs, Mapping):
                        size = inputs.get("viewportSize")
                        if isinstance(size, Mapping):
                            values = [size.get(key) for key in ("minPx", "preferredPx", "maxPx")]
                            if (not all(type(value) is int for value in values)
                                    or not 280 <= values[0] < values[2] <= 960
                                    or not values[0] <= values[1] <= values[2]):
                                report(at + ".inputs.viewportSize", "Resizable viewport requires 280 <= minPx <= preferredPx <= maxPx <= 960 and minPx < maxPx.")
                    if is_steps:
                        key = inputs.get("selectedStateKey")
                        identity = inputs.get("itemIdKey")
                        actions = item.get("actions") or []
                        if (not isinstance(key, str) or not isinstance(identity, str) or item.get("collection")
                                or not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], Mapping)
                                or set(actions[0]) - {"id", "on", "type", "params"}
                                or actions[0].get("on") != "select" or actions[0].get("type") != "updateState"
                                or actions[0].get("params") != {key: "$event." + identity}):
                            report(at + ".actions", "Steps may only select an inspected identity in one local cursor; owner commands remain independently exposed.")
                    if is_summary and (item.get("actions") or item.get("collection")):
                        report(at + ".actions", "Read-only summary rows cannot declare actions or an interactive collection contract.")
                    if item.get("type") == "item.details" and isinstance(inputs, Mapping) and "fieldStack" in inputs:
                        if inputs["fieldStack"] is not True or inputs.get("statusStrip") is True:
                            report(at + ".inputs.fieldStack", "fieldStack is an explicit presentation, exclusive with statusStrip.")
                    children = item.get("children")
                    if children is not None:
                        is_preview = item.get("type") == "visual.workspacePreview"
                        if item.get("type") not in {"layout.group", "visual.workspacePreview"} or not isinstance(children, list) or len(children) > 100:
                            report(at + ".children", "Only a group or a Preview can own up to 100 direct children.")
                        else:
                            for i, child in enumerate(children):
                                child_path = f"{at}.children[{i}]"
                                if is_preview and (not isinstance(child, Mapping) or child.get("slot") != "header"):
                                    report(child_path + ".slot", "A Preview child must use the header slot.")
                                widget(child, child_path, level + 1)

                for index, item in enumerate(value["widgets"]):
                    widget(item, f"{path}.widgets[{index}]", 0)
            for key, child in value.items():
                if key not in {"widgets", "children", "inputs", "dataSource", "prototypeFixture"}:
                    visit(child, f"{path}.{key}", depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]", depth + 1)

    visit(document, "$")
    return findings
