"""Check statically known WebUI arguments against the selected package."""

from __future__ import annotations

import re
from typing import Any, Iterator, Mapping

from adaos.domain.invocation import InvocationAdmissionError
from adaos.services.applications.invocation_execution import validate_operation_input
from adaos.services.scenario.validation import _walk_objects

_REFERENCE = re.compile(r"\$(?:state|event|client|data)(?:\.[\w.-]+|$)")


def _unresolved_paths(value: Any, path: tuple[str | int, ...] = ()) -> Iterator[tuple[str | int, ...]]:
    if isinstance(value, str) and _REFERENCE.search(value):
        yield path
    elif isinstance(value, dict):
        if value.get("kind") == "expression" and isinstance(value.get("op"), str):
            yield path
        else:
            for key, item in value.items():
                yield from _unresolved_paths(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _unresolved_paths(item, (*path, index))


def webui_tool_inputs(
    payload: Mapping[str, Any],
) -> Iterator[tuple[str, str, Mapping[str, Any], frozenset[tuple[str | int, ...]]]]:
    for path, item in _walk_objects(payload):
        if item.get("type") == "callSkill":
            target = str(item.get("target") or "").strip()
            call = item
        elif isinstance(source := item.get("dataSource"), Mapping) and source.get("kind") == "skill":
            target = str(source.get("name") or "").strip()
            call = source
            path = f"{path}.dataSource"
        else:
            continue
        params = call.get("params")
        if params is not None and not isinstance(params, Mapping):
            continue  # The entire argument object is bound at runtime.
        arguments = dict(params or {})
        unresolved = frozenset(_unresolved_paths(arguments))
        request_id = str(call.get("requestIdParam") or "").strip()
        if request_id and (not arguments.get(request_id) or (request_id,) in unresolved):
            arguments[request_id] = None
            unresolved |= {(request_id,)}
        yield path, target.replace(":", ".", 1), arguments, unresolved


def webui_input_problem(
    skill: Mapping[str, Any], tool: str, arguments: Mapping[str, Any],
    unresolved: frozenset[tuple[str | int, ...]],
) -> str | None:
    declarations = skill.get("tools") or ()
    tools = declarations if isinstance(declarations, Mapping) else {
        str(item.get("name") or ""): item for item in declarations if isinstance(item, Mapping)
    }
    spec = tools.get(tool)
    exports = (skill.get("exports") or {}).get("tools") or ()
    exported = {str(item.get("name") if isinstance(item, Mapping) else item) for item in exports}
    if not isinstance(spec, Mapping) or exported and tool not in exported:
        return "tool is absent from the packaged interface"
    try:
        validate_operation_input(spec.get("input_schema"), arguments, unresolved=unresolved)
    except InvocationAdmissionError as exc:
        return exc.reason
    return None
