"""Read an existing related Prototype record before admitting a command."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any


PROPERTY = "related_record_precondition"


def related_precondition_provider_profile(contract: dict[str, Any], *, enabled: bool, strict: bool) -> None:
    for kind in ("command", "sourceTransitionCommand"):
        command = contract["$defs"][kind]
        if enabled and strict:
            command["required"].append(PROPERTY)
        elif not enabled:
            command["properties"].pop(PROPERTY, None)
    if not enabled:
        contract["$defs"].pop("relatedRecordPrecondition", None)


def related_precondition_findings(
    document: Mapping[str, Any], *, valid_value: Callable[[Mapping[str, Any], Any], bool],
) -> list[dict[str, Any]]:
    relationships = {row["id"]: row for row in document.get("relationships", [])}
    resources = {row["id"]: row for row in document["resources"]}
    views = {row["id"]: row for row in document["views"]}
    findings = []
    for command in document["commands"]:
        guard = command.get(PROPERTY)
        if guard is None:
            continue
        relation = relationships.get(guard["relationship_ref"])
        resource = (views.get(command["view_ref"]) or {}).get("resource_ref")
        if command["kind"] not in {"update", "transition", "delete"}:
            detail = "A related record precondition applies to a command on an existing record."
        elif (
            not relation
            or relation["cardinality"] not in {"one_to_one", "many_to_one"}
            or relation["from_resource_ref"] != resource
            or relation["to_resource_ref"] == resource
        ):
            detail = "Use a declared outbound relationship from the command's resource to another Prototype resource."
        elif relation["from_field_ref"] in set(command["input_field_refs"]) | set(command.get("fixed_values") or {}):
            detail = "A guarded command cannot also change the relationship used to establish its eligibility."
        else:
            target = resources.get(relation["to_resource_ref"]) or {}
            field = next((item for item in target.get("fields", []) if item["id"] == guard["target_field_ref"]), None)
            detail = None if field and valid_value(field, guard["equals"]) else (
                "Use a declared property of the related resource and an exact value allowed by its field contract."
            )
        if detail:
            findings.append({"code": "semantic.related_record_precondition_invalid", "gate": "G8", "owner": "candidate",
                             "path": f"$.commands.@{command['id']}.{PROPERTY}", "detail": detail})
    return findings


def compile_related_preconditions(
    commands: Sequence[Mapping[str, Any]], relationships: Sequence[Mapping[str, Any]],
    *, resource_type: Callable[[str], str],
) -> dict[str, dict[str, Any]]:
    by_id = {row["id"]: row for row in relationships}
    result = {}
    for command in commands:
        guard = command.get(PROPERTY)
        if guard is None:
            continue
        relation = by_id[guard["relationship_ref"]]
        result[command["id"]] = {
            "source_field_ref": relation["from_field_ref"],
            "target_resource_type": resource_type(relation["to_resource_ref"]),
            "target_key_field_ref": relation["to_field_ref"],
            "target_field_ref": guard["target_field_ref"],
            "equals": guard["equals"],
        }
    return result


def project_related_command_availability(
    webui: dict[str, Any], resource_policies: Mapping[str, Any],
) -> None:
    from adaos.services.resources.prototype import COMMAND_AVAILABILITY_FIELD, COMMAND_AVAILABILITY_INCLUDE

    guarded_resources = {
        resource_type: policy["related_record_preconditions"]
        for resource_type, policy in resource_policies.items()
        if policy.get("related_record_preconditions")
    }
    application = webui["ui"]["application"]
    schemas = [application["desktop"]["pageSchema"], *(modal["schema"] for modal in application.get("modals", {}).values())]
    for schema in schemas:
        for widget in schema.get("widgets", ()):
            if widget["type"] == "item.details":
                record_actions = [action for action in widget.get("actions", ()) if action.get("recordAvailabilityKey")]
                if record_actions:
                    source = widget["dataSource"]
                    resource_type = source["resourceType"]
                    tags = set(source.get("invalidationTags", ())) | {f"resource:{resource_type}"}
                    related = guarded_resources.get(resource_type, {})
                    tags.update(f"resource:{related[action['id']]['target_resource_type']}"
                                for action in record_actions if action["id"] in related)
                    source["invalidationTags"] = sorted(tags)
                    query = source["query"]
                    query["include"] = list(dict.fromkeys([*query.get("include", ()), COMMAND_AVAILABILITY_INCLUDE]))
                continue
            if widget["type"] not in {"ui.form", "ui.table", "ui.list"}:
                continue
            data_source = widget.get("dataSource") or {}
            resource_type = data_source.get("resourceType")
            guards = guarded_resources.get(resource_type, {})
            buttons = [button for button in widget["inputs"].get("buttons", ()) if button["id"] in guards]
            if not buttons:
                continue
            query = data_source.setdefault("query", {})
            query["include"] = list(dict.fromkeys([*query.get("include", ()), COMMAND_AVAILABILITY_INCLUDE]))
            tags = {f"resource:{resource_type}", *(f"resource:{guards[button['id']]['target_resource_type']}" for button in buttons)}
            data_source["invalidationTags"] = sorted(tags)
            for button in buttons:
                path = f"{COMMAND_AVAILABILITY_FIELD}.{button['id']}"
                if widget["type"] == "ui.form":
                    condition = f"$state.{path} === true"
                    if button.get("enabledIf"):
                        condition = f"({condition}) && ({button['enabledIf']})"
                    button["enabledIf"] = condition
                else:
                    button.update(whenKey=path, whenEquals=True)


def retained_related_precondition_findings(
    previous: Mapping[str, Any] | None, current: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if not previous:
        return []
    previous = previous.get("document", previous)
    related = [row for row in previous.get("commands", []) if row.get(PROPERTY)]
    if not related:
        return []
    before = {row["id"]: row for row in previous.get("relationships", [])}
    after = {row["id"]: row for row in current["relationships"]}
    commands = {row["id"]: row for row in current["commands"]}
    relationship_fields = ("from_resource_ref", "from_field_ref", "to_resource_ref", "to_field_ref", "cardinality")
    findings = []
    for command in related:
        guard = command[PROPERTY]
        key = guard["relationship_ref"]
        old_link = before.get(key) or {}
        new_link = after.get(key) or {}
        if guard != commands.get(command["id"], {}).get(PROPERTY) or any(
            old_link.get(field) != new_link.get(field) for field in relationship_fields
        ):
            findings.append({"code": "semantic.related_record_precondition_changed", "gate": "G8", "owner": "candidate",
                             "path": f"$.commands.@{command['id']}.{PROPERTY}",
                             "detail": "Retain the related record precondition and its declaring relationship in a Prototype revision."})
    return findings
