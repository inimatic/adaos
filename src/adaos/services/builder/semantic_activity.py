"""Purpose-first activity composition.

An activity is a reviewed presentation of existing semantic owners. It is
not a workflow, permission, or new source of operational truth. The first
journey profile deliberately admits only explicit fixture observations.
"""
from __future__ import annotations

import copy
import hashlib
import re
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterator

from .interface_locales import INTERFACE_LOCALES
from .workflow import BuilderWorkflowError


ACTIVITY_DEFINITIONS = (
    "activityId", "activityText", "activityMemberRef", "activityExperience",
    "activityMoment", "activityDecision", "activityFixtureObservation",
    "activityFixtureMoment", "activityGeometry",
)

def activity_text_slots(activity: Mapping[str, Any]):
    """Enumerate only text slots; retain their exact semantic owner and path."""
    yield None, ".goal", activity["goal"]
    for index, moment in enumerate(activity["moments"]):
        prefix = f".moments[{index}]"
        for key in ("label", "caption", "purpose", "guidance", "advice"):
            if moment.get(key) is not None:
                yield moment["id"], prefix + "." + key, moment[key]
        if moment.get("decision"):
            for key in ("question", "guidance"):
                if moment["decision"].get(key) is not None:
                    yield moment["id"], prefix + ".decision." + key, moment["decision"][key]
    if activity.get("observation"):
        for index, row in enumerate(activity["observation"]["states"]):
            yield None, f".observation.states[{index}].status_label", row["status_label"]


def activity_uses_messages(activity: Mapping[str, Any]) -> bool:
    return any(value.get("kind") == "message" for _, _, value in activity_text_slots(activity))


def activity_uses_geometry(activity: Mapping[str, Any]) -> bool:
    return isinstance(activity.get("geometry"), Mapping)


def activity_uses_advice(activity: Mapping[str, Any]) -> bool:
    # An explicitly selected nullable slot is the newer grammar even when
    # a particular moment has no extra advice. Older source is unchanged.
    return any("advice" in moment for moment in activity.get("moments") or [])


_FIELD_VALUE = re.compile(r"^fixture\.fields\.([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})\.value$")


def field_value_identity(selector: str) -> str | None:
    """One existing field by stable identity, never an array index or expression."""
    match = _FIELD_VALUE.fullmatch(selector)
    return match.group(1) if match else None


def activity_uses_field_values(activity: Mapping[str, Any]) -> bool:
    return any(field_value_identity(parameter["field"]) is not None
               for _, _, value in activity_text_slots(activity) for parameter in value.get("parameters") or [])


def _legacy_parameter_field(message: dict[str, Any]) -> None:
    field = message["properties"]["parameters"]["items"]["properties"]
    if "anyOf" in field["field"]:
        field["field"] = copy.deepcopy(field["field"]["anyOf"][0])


def activity_definition_shapes(definitions: Mapping[str, Any], *, geometry: bool = False,
                               deferred_content: bool = False, field_values: bool = False,
                               advice: bool = False) -> dict[str, Any]:
    """The new optional projection may not change the retained 1.3/1.4 pins."""
    shapes = {name: copy.deepcopy(definitions[name]) for name in ACTIVITY_DEFINITIONS}
    if not geometry:
        shapes.pop("activityGeometry")
        shapes["activityExperience"]["properties"].pop("geometry", None)
    if not deferred_content:
        shapes["activityExperience"]["properties"].pop("deferred_content",None)
        shapes["activityMoment"]["properties"]["focal_refs"]["minItems"]=1
    if not field_values:
        _legacy_parameter_field(shapes["activityText"]["anyOf"][1])
    if not advice:
        shapes["activityMoment"]["properties"].pop("advice", None)
    else:
        shapes["activityMoment"]["required"].append("advice")
    return shapes


def legacy_activity_text_shape(definition: Mapping[str, Any]) -> dict[str, Any]:
    """Exact previous (1.3) authority and grammar, not the newer union."""
    return copy.deepcopy(definition["anyOf"][0] if "properties" not in definition else definition)


_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")


def _parameter_value(parameter, owners, locales):
    surface = owners.get(parameter["surface_ref"])
    if surface is None or surface.get("binding_mode") != "fixture":
        raise ValueError("Message parameter must reference an existing fixture surface")
    identity = field_value_identity(parameter["field"])
    if identity is not None:
        if surface.get("capability_ref") != "item.details":
            raise ValueError("Field value parameter requires its admitted read-only field stack")
        matches = [row for row in surface["fixture"]["fields"] if row["id"] == identity]
        if len(matches) != 1:
            raise ValueError("Field value parameter must resolve one stable field identity")
        value = matches[0]["value"]
        if value is None:
            # Explicitly unobserved is different from a missing field. It
            # has the same local presentation fallback as the field stack.
            return {"translations": {locale: "Нет наблюдения" if locale == "ru" else "Not observed" for locale in locales}}
    else:
        value = surface
        for field in parameter["field"].split("."):
            value = value.get(field) if isinstance(value, Mapping) else None
    if isinstance(value, Mapping) and value and set(value) <= {"key", *INTERFACE_LOCALES}:
        if not all(isinstance(value.get(locale), str) and value[locale].strip() for locale in locales):
            raise ValueError("Localized message parameter lacks a template locale")
        return {"translations": {locale: value[locale] for locale in INTERFACE_LOCALES if locale in value}}
    if isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Message parameter field is not an existing scalar/localized value")


def _render_message(template, parameters, locale):
    def replace(match):
        value = parameters[match.group(1)]["value"]
        if isinstance(value, Mapping):
            return value["translations"][locale]
        return str(value).lower() if isinstance(value, bool) else str(value)
    return _PLACEHOLDER.sub(replace, template)


def _activity_copy(value, owners):
    if value.get("kind") != "message":
        return dict(value), {}
    translations = dict(value["translations"])
    parameters = {parameter["name"]: {"source": "literal",
        "value": _parameter_value(parameter, owners, translations)}
        for parameter in value["parameters"]}
    return translations, parameters


def message_placeholders_match(translations, parameters):
    names = {parameter["name"] for parameter in parameters}
    return len(names) == len(parameters) and all(
        set(_PLACEHOLDER.findall(text)) == names and "{" not in _PLACEHOLDER.sub("", text)
        and "}" not in _PLACEHOLDER.sub("", text) for text in translations.values())


def message_literal_segments(template):
    """Only template-owned complete text; do not join around parameter values."""
    slots = list(_PLACEHOLDER.finditer(template))
    left = 0
    parts = []
    for index, slot in enumerate([*slots, None]):
        part = template[left:slot.start() if slot else len(template)]
        # A substituted value could join an adjacent word at this boundary.
        # Do not let a split manufacture a new word boundary for source proof.
        if index:
            part = re.sub(r"^\w+", "", part)
        if slot is not None:
            part = re.sub(r"\w+$", "", part)
            left = slot.end()
        parts.append(part)
    return parts


def activity_copy_findings(activity, owners):
    findings = []
    for _, path, value in activity_text_slots(activity):
        if value.get("kind") != "message":
            continue
        parameters = value["parameters"]
        if not message_placeholders_match(value["translations"], parameters):
            findings.append((path, "Each message locale must use exactly its uniquely declared parameters", ()))
        if owners is not None:
            for index, parameter in enumerate(parameters):
                try:
                    _parameter_value(parameter, owners, value["translations"])
                except ValueError as exc:
                    findings.append((path + f".parameters[{index}]", str(exc), (parameter["surface_ref"],)))
    return findings


def accepted_presentation_copy_handoff(document: Mapping[str, Any], acceptance: Mapping[str, Any]) -> dict[str, Any] | None:
    """Independent Worker input projection of already accepted source meaning.

    There is no new data port or grant. Emit the copy dependency inventory
    separately from the exact existing Automation obligations, never derive
    an obligation from a message, parameter field or fixture value.
    """
    layout = document.get("layout") or {}
    activity = layout.get("activity") if isinstance(layout, Mapping) else None
    meaning = acceptance.get("admitted_meaning")
    if (document.get("schema") != "adaos.webui.semantic.v2"
            or acceptance.get("decision") != "accepted" or not isinstance(meaning, Mapping)):
        return None
    from .semantic_record_copy import record_title_sources, record_title_findings
    records = record_title_sources(document)
    slots = list(activity_text_slots(activity)) if isinstance(activity, Mapping) else []
    if not records and not any(value.get("kind") == "message" for _,_,value in slots):
        return None
    from adaos.domain.artifact_release import canonical_payload_digest
    semantic_digest = canonical_payload_digest(document)
    if meaning.get("semantic_digest") != semantic_digest:
        raise ValueError("Accepted typed presentation copy differs from its exact semantic source digest")
    owners = {"surface:" + row["id"]: row for row in document.get("capability_surfaces") or []}
    if (isinstance(activity, Mapping) and activity_copy_findings(activity, owners)) or record_title_findings(document):
        raise ValueError("Accepted presentation copy has unresolved data dependencies")
    accepted_refs = sorted({row["requirement_ref"] for row in acceptance.get("automation_requirements") or []})
    semantic_refs = sorted({row["requirement_ref"] for row in document.get("automation_requirements") or []})
    if accepted_refs != semantic_refs:
        raise ValueError("Accepted Automation obligations differ from the exact semantic source")
    result = {
        "schema": "adaos.builder.presentation_copy_handoff.v1",
        "semantic_digest": semantic_digest, "publication_ref": meaning.get("publication_ref"),
        "prototype_revision": acceptance.get("revision"), "webui_digest": acceptance.get("webui_digest"),
        "message_sources": [
            {"owner_ref": f"moment:{moment}" if moment else f"activity:{activity['id']}",
             "path": "$.layout.activity" + path,
             "parameters": [{**copy.deepcopy(parameter), "binding_mode": "fixture"} for parameter in value["parameters"]]}
            for moment, path, value in slots if value.get("kind") == "message"
        ] + records,
        "automation_requirement_refs": accepted_refs,
        "policy": "accepted_requirements_only; presentation_copy_never_grants_authority",
    }
    from jsonschema import Draft202012Validator
    schema = Path(__file__).resolve().parents[2] / "abi/builder.presentation_copy_handoff.v1.schema.json"
    Draft202012Validator(json.loads(schema.read_text("utf-8"))).validate(result)
    return result


def activity_provider_profile(
    contract: dict[str, Any], brief: Mapping[str, Any] | None, locales: list[str],
    *, candidate_activity: Mapping[str, Any] | None = None,
) -> None:
    """Only expose activity design for a reviewed interface or local admission."""
    layout = ((brief or {}).get("interface_context") or {}).get("layout") or {}
    activity = layout.get("activity") or candidate_activity
    # Strict providers need the accepted branch, not a conditional schema.
    contract.pop("if", None)
    contract.pop("else", None)
    if not isinstance(activity, Mapping):
        contract["properties"]["capability_surfaces"]["maxItems"] = 8
        contract["$defs"]["layout"]["properties"].pop("activity", None)
        for name in ACTIVITY_DEFINITIONS:
            contract["$defs"].pop(name, None)
        for name in ("semanticRef", "coverageTarget"):
            schema = contract["$defs"][name]
            if name == "coverageTarget":
                schema = schema["anyOf"][0]
            kinds = schema["properties"]["kind"]["enum"]
            schema["properties"]["kind"]["enum"] = [kind for kind in kinds if kind not in {"activity", "moment"}]
        return
    contract["$defs"]["layout"]["required"].append("activity")
    contract["properties"]["layout"] = {"$ref": "#/$defs/layout"}
    if activity_uses_geometry(activity):
        contract["$defs"]["activityExperience"]["required"].append("geometry")
    else:
        contract["$defs"]["activityExperience"]["properties"].pop("geometry", None)
        contract["$defs"].pop("activityGeometry", None)
    if activity.get("deferred_content")=="navigation_only":
        contract["$defs"]["activityExperience"]["required"].append("deferred_content")
    else:
        contract["$defs"]["activityExperience"]["properties"].pop("deferred_content",None)
        contract["$defs"]["activityMoment"]["properties"]["focal_refs"]["minItems"]=1
    if activity_uses_advice(activity):
        contract["$defs"]["activityMoment"]["required"].append("advice")
    else:
        contract["$defs"]["activityMoment"]["properties"].pop("advice",None)
    # Reviewed localized slots must survive strict wire admission unchanged.
    def text_signatures(value: Any) -> Iterator[tuple[str, ...]]:
        if isinstance(value, Mapping):
            if value and set(value) <= set(INTERFACE_LOCALES):
                yield tuple(code for code in INTERFACE_LOCALES if code in value)
            else:
                for child in value.values():
                    yield from text_signatures(child)
        elif isinstance(value, list):
            for child in value:
                yield from text_signatures(child)

    full_text = contract["$defs"]["activityText"]
    text = legacy_activity_text_shape(full_text)
    signatures = sorted(set(text_signatures(activity))) or [tuple(locales)]
    branches = [{"type": "object", "additionalProperties": False, "required": list(signature),
                 "properties": {locale: text["properties"][locale] for locale in signature}}
                for signature in signatures]
    literal = branches[0] if len(branches) == 1 else {"anyOf": branches}
    if activity_uses_messages(activity):
        message = copy.deepcopy(full_text["anyOf"][1])
        if not activity_uses_field_values(activity):
            _legacy_parameter_field(message)
        message["properties"]["translations"] = copy.deepcopy(literal)
        contract["$defs"]["activityText"] = {"anyOf": [*branches, message]}
    else:
        contract["$defs"]["activityText"] = literal


def activity_refs(layout: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    activity = layout.get("activity") or {}
    return {
        "activity": {activity["id"]: activity["id"]} if activity else {},
        "moment": {moment["id"]: moment["id"] for moment in activity.get("moments") or []},
    }


def activity_semantic_refs(layout: Mapping[str, Any]) -> set[str]:
    return {f"{kind}:{identity}" for kind, entries in activity_refs(layout).items() for identity in entries}


def moment_members(moment: Mapping[str, Any]) -> Iterator[tuple[str, list[str]]]:
    yield "focal_refs", moment["focal_refs"]
    yield "supporting_refs", moment["supporting_refs"]
    if moment["decision"] is not None:
        yield "decision.surface_refs", moment["decision"]["surface_refs"]


def compile_bound_activity_navigation(
    moments: list[Mapping[str, Any]], *,
    identifier: str, region: str, owner_state: str, inspected_key: str,
    subject_key: str, generation_key: str, scope_bindings: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Trusted source/Automation lowering over an existing owner state read.

    A model-facing Prototype still uses only the fixture grammar. This helper
    does not grant tools or create a dataSource for an arbitrary owner; the
    caller must bind the exact typed activity observation through its existing
    admitted owner read. Scope bindings match fields from that read against
    the current selection. Only local inspection is generated.
    """
    path_pattern = r"[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*"
    scope = tuple((scope_bindings or {}).items())
    for value in (owner_state, subject_key, generation_key, *(path for pair in scope for path in pair)):
        if not re.fullmatch(path_pattern, value):
            raise BuilderWorkflowError("Activity owner binding needs a bounded state path")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,127}", inspected_key):
        raise BuilderWorkflowError("Activity inspection needs a bounded local state key")
    ids = [row["id"] for row in moments]
    if not 2 <= len(ids) <= 8 or len(set(ids)) != len(ids) or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", identity) for identity in ids):
        raise BuilderWorkflowError("Bound journey needs distinct declared moment identities")
    owner = "$state." + owner_state
    cursor = "$state." + inspected_key
    # A late or foreign project read cannot make decisions or new inspection
    # states visible in the currently selected subject.
    scope_guard = "".join(f" && $state.{observed} === $state.{selected}" for observed, selected in scope)
    authority = (f"{owner}.state === 'ready' && {owner}.schema === 'adaos.ui.activity_observation.v1' && "
                 f"{owner}.subject_ref === $state.{subject_key}{scope_guard} && "
                 f"{owner}.generation === $state.{generation_key}")
    rows, guards, decisions = [], {}, {}
    for moment in moments:
        identity = moment["id"]
        value = f"{owner}.moments.{identity}"
        label = dict(moment["label"])
        row = {"id": identity, "title": label.get("en") or label.get("ru"), "title_i18n": {"translations": label},
               "status": value + ".status_label", "status_i18n": value + ".status_label_i18n",
               "current": value + ".current", "completed": value + ".completed", "disabled": value + ".disabled"}
        if moment.get("caption"):
            caption = dict(moment["caption"])
            row.update(subtitle=caption.get("en") or caption.get("ru"), subtitle_i18n={"translations": caption})
        rows.append(row)
        selected = f"({cursor} === '{identity}' || ({cursor} == null && {owner}.current_ref === '{identity}'))"
        guard = f"({authority}) && {value}.disabled === false && {selected}"
        guards[identity] = guard
        decisions[identity] = f"({guard}) && {owner}.current_ref === '{identity}'"
    nav = {"id": identifier, "type": "ui.list", "area": region,
           "title": "Your work", "title_i18n": {"translations": {"en": "Your work", "ru": "Ваша работа"}},
           "visibleIf": authority,
           "inputs": {"variant": "steps", "itemIdKey": "id", "titleKey": "title", "subtitleKey": "subtitle",
                      "statusKey": "status", "currentKey": "current", "completedKey": "completed",
                      "disabledKey": "disabled", "selectedStateKey": inspected_key, "defaultCurrent": True},
           "dataSource": {"kind": "static", "value": rows},
           "actions": [{"id": "inspect", "on": "select", "type": "updateState", "params": {inspected_key: "$event.id"}}]}
    return {"navigation": nav, "authority_guard": authority, "moment_guards": guards, "decision_guards": decisions,
            "historical_guard": f"({authority}) && {cursor} != null && {cursor} !== {owner}.current_ref",
            "unreachable_guard": f"({authority}) && !({' || '.join('(' + guard + ')' for guard in guards.values())})",
            "return_action": {"on": "click:return", "type": "updateState", "params": {inspected_key: None}}}


def normalize_activity_members(layout: Any, view_ids: Mapping[str, str], surface_ids: Mapping[str, str]) -> None:
    if not isinstance(layout, dict) or not layout.get("activity"):
        return
    activity = layout["activity"]

    def normalize(ref: str) -> str:
        kind, _, identity = ref.partition(":")
        identifiers = {"view": view_ids, "surface": surface_ids, "group": {}}[kind]
        return f"{kind}:{identifiers.get(identity, identity)}"

    if activity["companion_ref"] is not None:
        activity["companion_ref"] = normalize(activity["companion_ref"])
    if activity.get("geometry"):
        activity["geometry"]["viewport_refs"] = [normalize(ref) for ref in activity["geometry"]["viewport_refs"]]
    for moment in activity["moments"]:
        for _, members in moment_members(moment):
            members[:] = [normalize(ref) for ref in members]
    for _, _, value in activity_text_slots(activity):
        if value.get("kind") == "message":
            for parameter in value["parameters"]:
                parameter["surface_ref"] = normalize(parameter["surface_ref"])


def activity_layout_findings(
    layout: Mapping[str, Any], owners: Mapping[str, Mapping[str, Any]] | None = None,
    commands: list[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    activity = layout.get("activity")
    if not isinstance(activity, Mapping):
        return []
    findings: list[dict[str, Any]] = []
    activity_ref = f"activity:{activity['id']}"

    def report(code: str, path: str, detail: str, *refs: str) -> None:
        findings.append({"code": "semantic.activity_" + code, "path": "$.layout.activity" + path,
                         "detail": detail, "semantic_refs": [activity_ref, *refs]})

    for path, detail, refs in activity_copy_findings(activity, owners):
        report("copy_binding_invalid", path, detail, *refs)

    regions = {row["id"]: row for row in layout.get("regions") or []}
    header, focus = activity["header_region_ref"], activity["focus_region_ref"]
    if (layout.get("pattern") not in {"workbench", "split"}
            or regions.get(header, {}).get("role") != "toolbar"
            or regions.get(focus, {}).get("role") not in {"main", "collection"}):
        report("region_invalid", "", "Activity needs a toolbar header and a distinct primary region in an explicit workbench/split layout")
    elif any(regions[identity].get("wide") != "pane" or regions[identity].get("compact") not in {"pane", "stack"}
             for identity in (header, focus)):
        report("region_unreachable", "", "The activity header and primary focus must remain directly reachable on wide and compact viewports")
    workspace = layout.get("workspace") or {}
    mode_switcher = workspace.get("mode_switcher") or {}
    for mode in mode_switcher.get("modes") or []:
        if not {header, focus} <= set(mode["region_refs"]):
            report("mode_unreachable", "", "Every experience mode must retain its goal header and focus", f"mode:{mode['id']}")
    if activity_uses_geometry(activity):
        geometry = activity["geometry"]
        region_refs, viewport_refs = geometry["region_refs"], geometry["viewport_refs"]
        if not region_refs and not viewport_refs or len(set(region_refs)) != len(region_refs) or len(set(viewport_refs)) != len(viewport_refs):
            report("geometry_invalid", ".geometry", "Adjustable geometry must name distinct existing presentation targets")
        for index, ref in enumerate(region_refs):
            region = regions.get(ref) or {}
            sizes = [region.get(key) for key in ("min_px", "preferred_px", "max_px")]
            if (region.get("role") not in {"detail", "inspector", "utility", "navigation"}
                    or region.get("wide") != "pane" or region.get("compact") == "hidden"
                    or not all(type(value) is int for value in sizes) or not 160 <= sizes[0] < sizes[2] <= 2400
                    or not sizes[0] <= sizes[1] <= min(sizes[2], 1600)
                    or (mode_switcher.get("modes") and not any(ref in mode["region_refs"] for mode in mode_switcher["modes"]))):
                report("geometry_region_invalid", f".geometry.region_refs[{index}]", "Adjustable width needs a reachable bounded secondary pane with ordered min/preferred/max sizes", f"region:{ref}")
        if owners is not None:
            for index, ref in enumerate(viewport_refs):
                surface = owners.get(ref) or {}
                if (surface.get("capability_ref") != "visual.workspacePreview" or type(surface.get("min_height_px")) is not int
                        or not 280 <= surface["min_height_px"] < 960):
                    report("geometry_viewport_invalid", f".geometry.viewport_refs[{index}]", "Only an existing exact Preview with a non-fixed admitted height can be adjusted", ref)
    groups_by_ref = {f"group:{row['id']}": row for row in workspace.get("groups") or []}
    group_owners = {ref: {"region_role": group["region_ref"]} for ref, group in groups_by_ref.items()}
    grouped = {member["ref"] for group in groups_by_ref.values() for member in group["members"]}
    from .semantic_result_viewer import result_child_refs, result_items

    viewer_children = {
        ref: children for ref, row in (owners or {}).items()
        if (children := [child for item in result_items(row) for child in result_child_refs(item)])
    }
    grouped.update(child for children in viewer_children.values() for child in children)
    top_owners = {ref: row for ref, row in {**(owners or {}), **group_owners}.items() if ref not in grouped}

    def leaf_members(ref):
        pending = [ref]
        visited = set()
        while pending:
            member = pending.pop()
            if member in visited:
                continue
            visited.add(member)
            if member in groups_by_ref:
                pending.extend(entry["ref"] for entry in groups_by_ref[member]["members"])
            elif member in viewer_children:
                pending.extend(viewer_children[member])
            else:
                yield member

    companion = activity["companion_ref"]
    if companion is not None:
        if not companion.startswith("surface:"):
            report("companion_invalid", ".companion_ref", "A companion must reference a conversation surface", companion)
        if owners is not None:
            owner = top_owners.get(companion) or {}
            region = regions.get(owner.get("region_role"), {})
            if owner.get("capability_ref") != "ui.chat" or region.get("role") not in {"detail", "inspector", "utility"}:
                report("companion_invalid", ".companion_ref", "A companion must be an independently placed, inline conversation in a supporting body region", companion)
            elif region.get("wide") != "pane" or region.get("compact") == "hidden":
                report("companion_unreachable", ".companion_ref", "The companion needs a reachable presentation in its declared modes", companion)

    moments = activity["moments"]
    ids = [moment["id"] for moment in moments]
    if len(set(ids)) != len(ids):
        report("moment_identity_invalid", ".moments", "Moment IDs must be unique")
    if activity_uses_advice(activity) and not all("advice" in moment for moment in moments):
        report("advice_shape_invalid", ".moments", "The opt-in supplemental advice slot must be explicit (null if absent) on each moment")
    observation = activity["observation"]
    states = {}
    if activity["kind"] == "journey":
        if len(ids) < 2 or observation is None:
            report("observation_required", ".observation", "A journey needs at least two moments and an explicit fixture observation")
        else:
            states = {row["moment_ref"]: row for row in observation["states"]}
            if len(states) != len(observation["states"]) or set(states) != set(ids):
                report("observation_incomplete", ".observation.states", "Observation must specify each moment exactly once")
            for key in ("current_ref", "initial_inspected_ref"):
                if not states.get(observation[key], {}).get("eligible") or observation[key] not in ids:
                    report("inspection_unreachable", ".observation." + key, "Current and initially inspected moments must be explicitly reachable")
    elif len(ids) != 1 or observation is not None:
        report("focus_invalid", "", "An independent focus has exactly one moment and no invented journey state")

    if observation:
        for moment in moments:
            if moment.get("advice") is not None and states.get(moment["id"],{}).get("eligible") is False:
                report("advice_unreachable", ".moments", "An unavailable moment cannot own supplemental body advice", f"moment:{moment['id']}")

    empty=[moment for moment in moments if not moment["focal_refs"]]
    navigation_only=activity.get("deferred_content")=="navigation_only"
    if navigation_only and not empty:
        report("deferred_content_invalid",".deferred_content","Navigation-only content needs an explicitly unavailable moment")
    for moment in empty:
        if (not navigation_only or not observation or states.get(moment["id"],{}).get("eligible") is not False
                or moment["supporting_refs"] or moment["decision"] is not None):
            report("focal_missing",".moments", "An eligible moment needs focal work; only an explicitly unavailable navigation-only moment may omit all body content",f"moment:{moment['id']}")

    assigned: set[str] = set()
    mutable_resources = {owners.get(f"view:{command['view_ref']}", {}).get("resource_ref")
                         for command in (commands or []) if owners is not None}
    mutable_resources.discard(None)
    for index, moment in enumerate(moments):
        moment_ref = f"moment:{moment['id']}"
        for slot, references in moment_members(moment):
            for ref in references:
                path = f".moments[{index}].{slot}"
                if ref in assigned or ref == companion or ref in grouped:
                    report("member_conflict", path, "This profile moves each top-level realization into exactly one moment role", moment_ref, ref)
                assigned.add(ref)
                if owners is not None or ref.startswith("group:"):
                    owner = top_owners.get(ref)
                    if owner is None or owner.get("region_role") != focus:
                        report("member_unresolved", path, "Moment content must resolve to a top-level owner in the focus region", moment_ref, ref)
                    elif ref.startswith("view:") and (owner.get("surface") not in {None, "inline"} or owner.get("section")):
                        report("member_composition_conflict", path, "Modal or section view ownership cannot be moved", moment_ref, ref)
                # A historical moment is an inspection, not another editor
                # of current fixture state. A collection can realize commands
                # owned by another view of the same resource; refuse that
                # ambiguous historical realization rather than hiding buttons
                # after compilation or guessing the command attachment.
                if owners is not None and observation and moment["id"] != observation["current_ref"] and slot != "decision.surface_refs":
                    if any(member.startswith("view:") and owners.get(member, {}).get("resource_ref") in mutable_resources
                           or owners.get(member, {}).get("capability_ref") == "feedback.nextDecision" for member in leaf_members(ref)):
                        report("historical_mutation_ambiguous", path, "Historical moment content must not expose a mutable resource realization", moment_ref, ref)
    if owners is not None:
        remaining = {ref for ref, owner in top_owners.items()
                     if owner.get("region_role") == focus and ref not in assigned
                     and (not ref.startswith("view:") or owner.get("surface") in {None, "inline"} and not owner.get("section"))}
        if remaining:
            report("member_unassigned", ".moments", "Activity focus owners must have an explicit human-purpose role: " + ", ".join(sorted(remaining)), *sorted(remaining))
    return findings


def compile_activity_experience(
    document: Mapping[str, Any], webui: dict[str, Any], source_map: dict[str, list[str]],
    dictionaries: dict[str, dict[str, str]], *, localize: Any,
) -> None:
    """Lower the admitted activity to ordinary, typed, declarative widgets."""
    activity = document["layout"].get("activity")
    if not activity:
        return
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = page["widgets"]
    prefix = "ui.application.desktop.pageSchema"
    root = "activity-" + activity["id"]
    header, focus = activity["header_region_ref"], activity["focus_region_ref"]
    by_ref = {f"surface:{row['id']}": row for row in document.get("capability_surfaces") or []}

    def text(value, key):
        translations, parameters = _activity_copy(value, by_ref)
        fallback, spec = localize({"key": f"activity.{document['document_id']}.{activity['id']}.{key}", **translations}, dictionaries)
        if value.get("kind") == "message":
            # Keep the message key and templates separate from the data. The
            # scalar fallback also works in an older renderer; it is not an
            # additional authored requirement.
            spec.update(translations=translations, dataParams=parameters)
            locale = next(code for code in dictionaries if code in translations)
            fallback = _render_message(translations[locale], parameters, locale)
        return fallback, spec

    def path(identifier):
        return prefix + ".widgets.@" + identifier

    from adaos.services.ui_widget_inputs import flatten_widgets
    from .semantic_workspace import workspace_member_widget_id
    reserved = {widget["id"] for widget in flatten_widgets(widgets)}

    def reserve(identifier):
        if identifier in reserved:
            raise BuilderWorkflowError(f"Activity projection collides with widget {identifier!r}")
        reserved.add(identifier)
        return identifier

    def group(identifier, area, title, description=None, *, surface="card", heading="section", level=2,
              children=None, visible=None):
        inputs = {"layout": "stack", "gap": "md", "surface": surface, "headingSize": heading, "headingLevel": level}
        node = {"id": reserve(identifier), "type": "layout.group", "area": area, "inputs": inputs, "children": children or []}
        if title is not None:
            node["title"], node["title_i18n"] = text(title, identifier + ".title")
        if description is not None:
            inputs["description"], inputs["description_i18n"] = text(description, identifier + ".description")
        if visible is not None:
            node["visibleIf"] = visible
        return node

    def take_members(refs):
        children = []
        for ref in refs:
            identifier = workspace_member_widget_id(ref)
            owned = {identifier}
            if ref.startswith("view:"):
                owned.update({"queries-" + identifier, "open-" + identifier})
            found = [widget for widget in widgets if widget["id"] in owned]
            if not any(widget["id"] == identifier for widget in found):
                raise BuilderWorkflowError(f"Activity member {ref!r} has no inline realization")
            children.extend({**widget, "slot": "body"} for widget in found)
            widgets[:] = [widget for widget in widgets if widget["id"] not in owned]
        return children

    def remap_members(parent, children):
        for child in children:
            old = path(child["id"])
            new = path(parent["id"]) + ".children.@" + child["id"]
            for references in source_map.values():
                references[:] = [new + ref[len(old):] if ref == old or ref.startswith(old + ".") else ref for ref in references]

    # Unlike a step wizard, inspection has its own cursor. It neither changes
    # current owner state nor completes anything, even when looking backward.
    observation = activity["observation"]
    nav = None
    inspected_key = None
    current = observation["current_ref"] if observation else None
    if observation:
        inspected_key = "activity_" + hashlib.sha256(f"{document['document_id']}:{activity['id']}".encode()).hexdigest()[:16] + "_inspected"
        if inspected_key in page["initialState"]:
            raise BuilderWorkflowError("Activity inspection key collides with existing state")
        page["initialState"][inspected_key] = observation["initial_inspected_ref"]
        states = {row["moment_ref"]: row for row in observation["states"]}
        rows = []
        for moment in activity["moments"]:
            identity = moment["id"]
            state = states[identity]
            title, localized = text(moment["label"], identity + ".label")
            status, status_i18n = text(state["status_label"], identity + ".status")
            row = {"id": identity, "title": title, "title_i18n": localized, "status": status, "status_i18n": status_i18n,
                   "completed": state["status"] == "completed", "current": identity == current, "disabled": not state["eligible"]}
            if moment["caption"] is not None:
                # Advisory copy only. The shared steps renderer may omit the
                # subtitle at reduced capacity; exact state/identity remains.
                row["subtitle"], row["subtitle_i18n"] = text(moment["caption"], identity + ".caption")
            rows.append(row)
        label, localized = text({"en": "Activity · demonstration state", "ru": "Этапы работы · демонстрационные данные"}, "steps")
        nav = {"id": reserve(root + "-steps"), "type": "ui.list", "area": header, "title": label, "title_i18n": localized,
               "inputs": {"variant": "steps", "itemIdKey": "id", "titleKey": "title", "subtitleKey": "subtitle", "statusKey": "status",
                          "currentKey": "current", "completedKey": "completed", "disabledKey": "disabled", "selectedStateKey": inspected_key},
               "dataSource": {"kind": "static", "literal": True, "value": rows},
               "actions": [{"id": "inspect", "on": "select", "type": "updateState", "params": {inspected_key: "$event.id"}}]}

    goal = group(root + "-goal", header, {k: v for k, v in document["title"].items() if k in INTERFACE_LOCALES},
                 activity["goal"], surface="plain", heading="page", level=1)
    widgets.insert(0, goal)
    activity_paths = [path(goal["id"])]
    if nav:
        # Keep the existing mode switcher before steps when present.
        toolbar = [i for i, widget in enumerate(widgets) if widget["area"] == header]
        widgets.insert(max(toolbar) + 1, nav)
        activity_paths.append(path(nav["id"]))

    companion_region = None
    if activity["companion_ref"]:
        companion_region = by_ref[activity["companion_ref"]]["region_role"]
        children = take_members([activity["companion_ref"]])
        companion = group(root + "-companion", companion_region, None, children=children)
        widgets.append(companion)
        remap_members(companion, children)
        activity_paths.append(path(companion["id"]))

    for moment in activity["moments"]:
        identity = moment["id"]
        eligible = not observation or states[identity]["eligible"]
        if not eligible and not moment["focal_refs"] and activity.get("deferred_content")=="navigation_only":
            # The exact disabled step retains identity/status/eligibility;
            # do not create a hidden fake result or another source of data.
            source_map[f"moment:{identity}"]=[path(nav["id"])]
            continue
        visible = (f"$state.{inspected_key} === '{identity}'" if eligible else "false") if inspected_key else None
        base = root + "-" + identity
        moment_paths = []
        if observation and eligible and identity != current:
            current_label, current_parameters = _activity_copy(next(row["label"] for row in activity["moments"] if row["id"] == current), by_ref)
            current_label = {code: _render_message(value, current_parameters, code) for code, value in current_label.items()} if current_parameters else current_label
            message = {code: template.format(label=current_label.get(code) or next(iter(current_label.values())))
                       for code, template in (("en", "You are inspecting a different moment. Current work: {label}."),
                                              ("ru", "Вы просматриваете другой этап. Текущая работа: {label}."))}
            label, localized = text({"en": "Return to current work", "ru": "К текущей работе"}, "return")
            command = {"id": reserve(base + "-return"), "type": "ui.actions", "area": focus, "slot": "body",
                       "inputs": {"buttons": [{"id": "return", "label": label, "label_i18n": localized}]},
                       "actions": [{"on": "click:return", "type": "updateState", "params": {inspected_key: current}}]}
            context = group(base + "-context", focus, None, message, surface="emphasized", children=[command], visible=visible)
            widgets.append(context)
            moment_paths.append(path(context["id"]))
        heading = group(base + "-heading", focus, moment["purpose"], moment["guidance"],
                        surface="plain", heading="page", visible=visible)
        if moment.get("advice") is not None:
            heading["inputs"]["advice"], heading["inputs"]["advice_i18n"] = text(moment["advice"], heading["id"]+".advice")
        widgets.append(heading)
        moment_paths.append(path(heading["id"]))
        for role, refs in moment_members(moment):
            if role == "decision.surface_refs":
                decision = moment["decision"]
                title, description = decision["question"], decision["guidance"]
                suffix, surface = "decision", "emphasized"
                if observation and identity != current:
                    # No historical decision may silently become current.
                    # Keep source ownership, but do not show these controls.
                    node_visible = "false"
                else:
                    node_visible = visible
            else:
                if not refs:
                    continue
                title, description = None, None
                suffix = "focal" if role == "focal_refs" else "supporting"
                surface = "card" if role == "focal_refs" else "outlined"
                node_visible = visible
            children = take_members(refs)
            node = group(base + "-" + suffix, focus, title, description,
                         surface=surface, children=children, visible=node_visible)
            widgets.append(node)
            remap_members(node, children)
            moment_paths.append(path(node["id"]))
        source_map[f"moment:{identity}"] = moment_paths
        activity_paths.extend(moment_paths)

    # Role describes behavior, not a hard-coded position in the visual grid.
    layout = page["layout"]
    for projection in [layout, *layout.get("variants", [])]:
        for region in projection["regions"]:
            if region["id"] == header:
                region["placement"] = {"band": "top", "order": 0}
            elif region["id"] == companion_region:
                region["placement"] = {"band": "body", "order": 0}
            elif region["id"] == focus:
                region["placement"] = {"band": "body", "order": 10}
    if activity_uses_geometry(activity):
        geometry = activity["geometry"]
        adjustable = set(geometry["region_refs"])
        for projection in [layout, *layout.get("variants", [])]:
            for region in projection["regions"]:
                if region["id"] in adjustable:
                    region["size"].update(resizable=True, remember=True, preferenceMode="scoped")
        from adaos.services.ui_widget_inputs import flatten_widgets
        realized = {"surface:" + row["id"]: row for row in flatten_widgets(widgets)}
        for ref in geometry["viewport_refs"]:
            preview = realized.get(ref)
            if not preview or preview.get("type") != "visual.workspacePreview" or "minHeight" not in (preview.get("inputs") or {}):
                raise BuilderWorkflowError("Exact adjustable viewport realization missing: " + ref)
            minimum = preview["inputs"].pop("minHeight")
            preview["inputs"]["viewportSize"] = {"minPx": minimum, "preferredPx": max(420, minimum), "maxPx": 960,
                                                "remember": True, "preferenceMode": "scoped"}
    source_map["activity:" + activity["id"]] = activity_paths + [prefix + ".layout"]
    page["meta"]["builder"]["activity_experience"] = {
        "id": activity["id"], "kind": activity["kind"],
        "observation": "fixture" if observation else "none",
    }
