"""Owned component family declarations and deterministic consumer projections.

This is a bounded C2 contract, not a second capability registry. Component ids
describe renderer roles; concrete tools never establish a semantic identity.
"""
from __future__ import annotations

import copy
import json
import re
from functools import lru_cache
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Mapping
from jsonschema import Draft202012Validator

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.webui_interaction import webui_interaction_identity

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "abi" / "ui.collection_editor.contract.v1.json"
WORKSPACE_CONTRACT_PATH = CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.json")
_RETAINED_WORKSPACE_CONTRACTS = {
    "1.1.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.1.0.json"),
    "1.2.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.2.0.json"),
    # 1.4 is opt-in for reviewed typed-copy activity designs. The default
    # 1.3 declaration remains exactly the already qualified family.
    "1.4.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.4.0.json"),
    "1.5.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.5.0.json"),
    "1.6.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.6.0.json"),
    "1.7.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.7.0.json"),
    "1.8.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.8.0.json"),
    "1.9.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.9.0.json"),
    "1.10.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.10.0.json"),
    "1.11.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.11.0.json"),
    "1.12.0": CONTRACT_PATH.with_name("ui.workspace_observation.contract.v1.12.0.json"),
}
_WORKSPACE_GRAMMAR_LEVEL = {f"1.{level}.0": level for level in range(1, 13)}
WORKSPACE_INFORMATION_SURFACES = frozenset({"item.details", "ui.list.summary"})
WORKSPACE_REVIEW_SURFACES = frozenset({"visual.resultViewer", "feedback.nextDecision"})
WORKSPACE_EXPLICIT_SURFACES = WORKSPACE_INFORMATION_SURFACES | WORKSPACE_REVIEW_SURFACES | {"visual.metricChart"}


def workspace_profile_version(surface_refs, *, activity: bool | Mapping[str, Any] = False,
                              composition: Mapping[str, Any] | None = None) -> str:
    """Use the original exact qualified profile unless a reviewed new port needs more."""
    from .builder.semantic_workspace import (
        NESTED_WORKSPACE_PROFILE, STRUCTURAL_GROUP_PROFILE, has_nested_workspace_groups, has_untitled_workspace_groups,
    )

    surface_refs = set(surface_refs)
    if surface_refs & WORKSPACE_REVIEW_SURFACES:
        return "1.12.0"
    if "visual.metricChart" in surface_refs or has_nested_workspace_groups(composition):
        return NESTED_WORKSPACE_PROFILE
    if has_untitled_workspace_groups(composition):
        return STRUCTURAL_GROUP_PROFILE
    if isinstance(activity, Mapping):
        from .builder.semantic_activity import activity_uses_field_values, activity_uses_advice
        if activity_uses_advice(activity):
            return "1.9.0"
        if activity_uses_field_values(activity):
            return "1.8.0"
    if isinstance(activity,Mapping) and activity.get("deferred_content")=="navigation_only":
        return "1.7.0"
    if surface_refs & WORKSPACE_INFORMATION_SURFACES:
        return "1.6.0"
    if activity:
        from .builder.semantic_activity import activity_uses_geometry, activity_uses_messages
        if isinstance(activity, Mapping) and activity_uses_geometry(activity):
            return "1.5.0"
        if isinstance(activity, Mapping) and activity_uses_messages(activity):
            return "1.4.0"
        return "1.3.0"
    return "1.2.0" if "visual.workspacePreview" in surface_refs else "1.1.0"


def _workspace_contract_path(version: str | None = None) -> Path:
    if version is None or version == "1.3.0":
        return WORKSPACE_CONTRACT_PATH
    path = _RETAINED_WORKSPACE_CONTRACTS.get(version)
    if path is None:
        raise ValueError("component_contract.workspace_profile_unknown:" + str(version))
    return path

_RETAINED_COLLECTION_CONTRACTS = {
    "1.5.0": CONTRACT_PATH.with_name("ui.collection_editor.contract.v1.5.0.json"),
}
_DECLARATION_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("component_declaration_scope", default=None)


def load_component_contract() -> dict[str, Any]:
    selected = _DECLARATION_SCOPE.get()
    if selected is not None:
        return copy.deepcopy(selected)
    content = CONTRACT_PATH.read_text(encoding="utf-8")
    schema_content = CONTRACT_PATH.with_name("ui.component_contract.v1.schema.json").read_text(encoding="utf-8")
    return copy.deepcopy(_validated_source(content, schema_content))


def load_workspace_component_contract(version: str | None = None) -> dict[str, Any]:
    """The separately owned, bounded functional-surface/composition family."""
    return copy.deepcopy(_validated_source(
        _workspace_contract_path(version).read_text(encoding="utf-8"),
        CONTRACT_PATH.with_name("ui.component_contract.v1.schema.json").read_text(encoding="utf-8"),
    ))


def choice_value_label_texts_shape() -> dict[str, Any]:
    """Owned runtime display overlay, not another model semantic data port."""
    declaration = json.loads(CONTRACT_PATH.with_name("ui.choice_value_label_texts.v1.schema.json").read_text(encoding="utf-8"))
    return {key: value for key, value in declaration.items() if key not in {"$schema", "$id"}}


def runtime_list_metadata_shape(shape: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Retain the semantic family pin; enrich its exact runtime item shape.

    The model continues to author choice values and locale sidecars through
    the existing semantic declaration. The materializer can attach exact
    display-only translations to those already owned tokens. Keep the two
    contracts distinct instead of silently rebasing an accepted source.
    """
    result = copy.deepcopy(dict(shape if shape is not None else load_component_contract()["input_shapes"]["ContractListMetadata"]))
    result["properties"]["valueLabelI18n"] = choice_value_label_texts_shape()
    return result


def _surface_grammar(contract: Mapping[str, Any]) -> dict[str, Any]:
    mappings = contract.get("surface_mappings") or {}
    if not mappings:
        return {}
    texts = tuple(CONTRACT_PATH.with_name(name).read_text(encoding="utf-8")
                  for name in ("webui.semantic.v2.schema.json", "builder.semantic_prototype_candidate.v2.schema.json"))
    return copy.deepcopy(_surface_grammar_cached(json.dumps(mappings, sort_keys=True), *texts))


@lru_cache(maxsize=8)
def _surface_grammar_cached(mappings_json: str, canonical_schema: str, candidate_schema: str) -> dict[str, Any]:
    mappings = json.loads(mappings_json)
    schemas = {"webui.semantic.v2.schema.json": json.loads(canonical_schema),
               "builder.semantic_prototype_candidate.v2.schema.json": json.loads(candidate_schema)}
    result = {}
    for capability, mapping in mappings.items():
        closures = {}
        for name, schema in schemas.items():
            definitions = schema["$defs"]
            definition = definitions.get(mapping["definition"], {})
            props = definition.get("properties", {})
            if (props.get("capability_ref", {}).get("const") != capability
                    or props.get("binding_contract", {}).get("const") != mapping["binding_contract"]
                    or props.get("binding_mode", {}).get("const") not in mapping["binding_modes"]
                    or props.get("fixture", {}).get("$ref") != "#/$defs/" + mapping["fixture_shape"]
                    or props.get("proof", {}).get("$ref") != "#/$defs/" + mapping["proof_shape"]):
                raise ValueError("component_contract.surface_schema_incompatible:" + capability)
            closure = {}
            def visit(value):
                if isinstance(value, Mapping):
                    ref = value.get("$ref")
                    if isinstance(ref, str) and ref.startswith("#/$defs/"):
                        target = ref.removeprefix("#/$defs/")
                        if target not in definitions:
                            raise ValueError("component_contract.surface_schema_unresolved:" + target)
                        if target not in closure:
                            closure[target] = definitions[target]
                            visit(definitions[target])
                    for child in value.values():
                        visit(child)
                elif isinstance(value, list):
                    for child in value:
                        visit(child)
            visit({"$ref": "#/$defs/" + mapping["definition"]})
            closures[name] = closure
        from .builder.semantic_schema_bounds import provider_schema_bounds
        candidate_bounds = provider_schema_bounds({"$defs": closures["builder.semantic_prototype_candidate.v2.schema.json"]})
        result[capability] = copy.deepcopy({**mapping, "grammar_digest": canonical_payload_digest(closures),
                                           "candidate_authoring_bounds": candidate_bounds})
    return result


@contextmanager
def component_contract_scope(declaration: Mapping[str, Any]):
    """Core-owned compilation scope; never exposed as model/tool write authority.

    Qualification can evolve an owned declaration through the actual projectors
    without rebasing another webspace's running jobs or changing global files.
    """
    selected = validate_component_contract(declaration)
    baseline = load_component_contract()
    if selected["owner"] != baseline["owner"] or selected["contract_id"] != baseline["contract_id"]:
        raise ValueError("component_contract.scope_owner_incompatible")
    token = _DECLARATION_SCOPE.set(selected)
    try:
        yield project_component_contract(selected)
    finally:
        _DECLARATION_SCOPE.reset(token)


@lru_cache(maxsize=16)
def _validated_source(content: str, schema_content: str) -> dict[str, Any]:
    value = json.loads(content)
    Draft202012Validator(json.loads(schema_content)).validate(value)
    return validate_component_contract(value)


def validate_component_contract(value: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(value))
    schema = json.loads(CONTRACT_PATH.with_name("ui.component_contract.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(result)
    if result.get("schema") != "adaos.ui.component_contract.v1":
        raise ValueError("component_contract.schema_invalid")
    for name in ("contract_id", "owner", "version", "projection_version", "applicability", "field_types",
                 "components", "mappings", "constraints", "state_ownership", "discovery_policy", "fixtures", "obligations"):
        if not result.get(name):
            raise ValueError("component_contract.missing:" + name)
    ids = [item["id"] for item in result["components"]]
    if len(ids) != len(set(ids)):
        raise ValueError("component_contract.duplicate_component")
    # A cross-family dependency is legal only through an explicitly declared
    # realization of another owned component, verified in the family union.
    dependency_refs = set(ids) | {
        identity for identity, realization in result["realizations"].items()
        if realization["owner"] != result["contract_id"] and identity.startswith("ui.")
    }
    for item in result["components"]:
        if not set(item["dependencies"]) <= dependency_refs or not set(item["required_inputs"]) <= set(item["properties"]):
            raise ValueError("component_contract.unresolved_dependency")
        shape_refs = result["shape_refs"].get(item["id"], {})
        if not set(shape_refs) <= set(item["properties"]) or not set(shape_refs.values()) <= set(result["input_shapes"]):
            raise ValueError("component_contract.unresolved_input_shape")
    for shape in result["input_shapes"].values():
        Draft202012Validator.check_schema(shape)
    mapping_ids = [item["id"] for item in result["mappings"]]
    if len(mapping_ids) != len(set(mapping_ids)):
        raise ValueError("component_contract.duplicate_mapping")
    if any(not set(item.get("context_mapping_refs", [])) <= set(mapping_ids) for item in result["components"]):
        raise ValueError("component_contract.context_mapping_unresolved")
    for mapping in result["mappings"]:
        if mapping["relation"] not in {"projection", "refinement", "alternative"}:
            raise ValueError("component_contract.relation_invalid")
        if not mapping["required"] or not set(mapping["required"]) <= set(ids) | set(result.get("realizations") or {}):
            raise ValueError("component_contract.incomplete_realization")
        if not set(mapping["obligations"]) <= set(result["obligations"]):
            raise ValueError("component_contract.obligation_unknown")
        if (mapping["relation"] == "alternative") != bool(mapping["alternatives"]):
            raise ValueError("component_contract.alternative_mismatch")
        if "choice" in mapping and mapping["choice"]["default"] not in mapping["alternatives"]:
            raise ValueError("component_contract.choice_default_unavailable")
    for capability, surface in (result.get("surface_mappings") or {}).items():
        if capability not in set(ids) | set(result["realizations"]) or surface["mapping_id"] not in mapping_ids:
            raise ValueError("component_contract.surface_realization_unresolved")
    _surface_grammar(result)
    return result


@lru_cache(maxsize=8)
def _composition_digest(canonical: str, candidate: str, brief: str, runtime: str | None = None,
                        typed_copy: bool = False, geometry: bool = False, information: bool = False,
                        deferred_content: bool = False, field_values: bool = False, advice: bool = False,
                        untitled: bool = False, nested: bool = False) -> str:
    # Retain all three typed forms of the accepted composition contract.
    shapes = {}
    for name, text in (("semantic", canonical), ("candidate", candidate), ("brief", brief)):
        definitions = json.loads(text)["$defs"]
        from .builder.semantic_workspace import retained_workspace_definitions
        shapes[name] = retained_workspace_definitions(definitions, untitled=untitled, nested=nested)
        if runtime is not None:
            from .builder.semantic_activity import activity_definition_shapes, legacy_activity_text_shape
            shapes[name].update(activity_definition_shapes(definitions, geometry=geometry,deferred_content=deferred_content,
                                                          field_values=field_values,advice=advice))
            if not typed_copy:
                shapes[name]["activityText"] = legacy_activity_text_shape(definitions["activityText"])
    if not shapes["semantic"] or not shapes["candidate"] or not shapes["brief"]:
        raise ValueError("component_contract.workspace_composition_unresolved")
    if runtime is not None:
        definitions = json.loads(runtime)["$defs"]
        shapes["runtime"] = {name: definitions[name] for name in ("groupInputs", "stepsListInputs", "fieldPath", "i18nTextSpec")}
        if not advice:
            # Supplemental advice is an explicit new semantic port. Do not
            # rebase the exact previous workspace composition pins.
            for name in ("advice", "advice_i18n"):
                shapes["runtime"]["groupInputs"]["properties"].pop(name,None)
        if information:
            shapes["runtime"].update({name:definitions[name] for name in ("summaryListInputs","detailsInputs")})
            # Exact owner-local choice captions are an additive runtime
            # display overlay, not a new semantic information surface or an
            # authorable port of the retained workspace profiles.
            shapes["runtime"]["detailsInputs"]["properties"]["fields"]["items"]["properties"].pop("valueLabelI18n", None)
        if typed_copy:
            shapes["runtime"].update({name: definitions[name] for name in ("i18nDataParameter", "i18nDataValue")})
        else:
            shapes["runtime"]["i18nTextSpec"] = copy.deepcopy(definitions["i18nTextSpec"])
            shapes["runtime"]["i18nTextSpec"]["oneOf"][1]["properties"].pop("dataParams", None)
        shapes["runtime"]["layoutRegion.placement"] = definitions["layoutRegion"]["properties"]["placement"]
        if geometry:
            shapes["runtime"].update({name: definitions[name] for name in ("layoutRegionSize", "workspacePreviewInputs", "workspaceViewportSize")})
    return canonical_payload_digest(shapes)


def _workspace_composition_grammar_digest(*, activity: bool = False, typed_copy: bool = False, geometry: bool = False,
                                          information: bool = False,deferred_content: bool = False,field_values: bool = False,
                                          advice: bool = False, untitled: bool = False, nested: bool = False) -> str:
    return _composition_digest(*(CONTRACT_PATH.with_name(name).read_text(encoding="utf-8") for name in (
        "webui.semantic.v2.schema.json", "builder.semantic_prototype_candidate.v2.schema.json",
        "builder.prototype_brief.v1.schema.json")), runtime=CONTRACT_PATH.with_name("webui.v1.schema.json").read_text(encoding="utf-8") if activity else None,
        typed_copy=typed_copy, geometry=geometry, information=information,deferred_content=deferred_content,
        field_values=field_values,advice=advice,untitled=untitled,nested=nested)


def project_component_contract(value: Mapping[str, Any] | None = None) -> dict[str, Any]:
    contract = validate_component_contract(value) if value is not None else load_component_contract()
    source_digest = canonical_payload_digest(contract)
    provenance = {"owner": contract["owner"], "contract_id": contract["contract_id"],
                  "version": contract["version"], "source_digest": source_digest,
                  "projection_version": contract["projection_version"],
                  "applicability": contract["applicability"]}
    surface_contracts = _surface_grammar(contract)
    workspace_level = _WORKSPACE_GRAMMAR_LEVEL.get(contract["version"], 0) if contract["contract_id"] == "ui.workspace_observation" else 0
    if surface_contracts:
        provenance["semantic_surface_grammar_digest"] = canonical_payload_digest(surface_contracts)
        if contract["contract_id"] == "ui.workspace_observation":
            provenance["workspace_composition_grammar_digest"] = _workspace_composition_grammar_digest(
                activity=workspace_level >= 3, typed_copy=workspace_level >= 4, geometry=workspace_level >= 5,
                information=workspace_level >= 6, deferred_content=workspace_level >= 7, field_values=workspace_level >= 8,
                advice=workspace_level >= 9, untitled=workspace_level >= 10, nested=workspace_level >= 11)
    units = []
    for component in contract["components"]:
        identity = component["id"]
        content = {**copy.deepcopy(component), "constraints": contract["constraints"],
                   "state_ownership": contract["state_ownership"],
                   "mappings": [item for item in contract["mappings"]
                                if identity in item["required"] or item["id"] in component.get("context_mapping_refs", [])]}
        if component["role"] == "editor":
            content["field_types"] = contract["field_types"]
        realization_refs = {ref for mapping in content["mappings"] for ref in mapping["required"]} | set(component["dependencies"])
        content["realizations"] = {ref: item for ref, item in contract["realizations"].items() if ref in realization_refs}
        content["input_shapes"] = {name: contract["input_shapes"][ref] for name, ref in contract["shape_refs"].get(identity, {}).items()}
        if surface_contracts:
            content["semantic_surfaces"] = {capability: surface for capability, surface in surface_contracts.items()
                if any(mapping["id"] == surface["mapping_id"] for mapping in content["mappings"])}
            if component.get("context_mapping_refs"):
                from .builder.semantic_schema_bounds import provider_schema_bounds
                from .builder.semantic_workspace import retained_workspace_definitions
                candidate_schema = json.loads(CONTRACT_PATH.with_name("builder.semantic_prototype_candidate.v2.schema.json")
                                              .read_text(encoding="utf-8"))
                definitions = candidate_schema["$defs"]
                composition = retained_workspace_definitions(definitions, untitled=workspace_level >= 10,
                                                             nested=workspace_level >= 11)
                bounds_schema = {"$defs": composition}
                if workspace_level >= 11:
                    bounds_schema.update(candidate_schema["else"]["then"])
                content["composition_authoring_bounds"] = provider_schema_bounds(bounds_schema)
                if workspace_level >= 3:
                    from .builder.semantic_activity import activity_definition_shapes, legacy_activity_text_shape
                    shapes = activity_definition_shapes(definitions, geometry=workspace_level >= 5,
                                                        deferred_content=workspace_level >= 7,
                                                        field_values=workspace_level >= 8, advice=workspace_level >= 9)
                    if workspace_level == 3:
                        shapes["activityText"] = legacy_activity_text_shape(definitions["activityText"])
                    content["activity_authoring_bounds"] = provider_schema_bounds({
                        "properties": {"capability_surfaces": {"maxItems": 24}},
                        "$defs": shapes
                    })
        locator = {"descriptor_id": "ui_capability_catalog", "item_id": identity,
                   "expected_source_digest": source_digest}
        units.append({"id": identity, "provenance": copy.deepcopy(provenance), "locator": locator,
                      "dependencies": list(component["dependencies"]), "content": content,
                      "content_digest": canonical_payload_digest(content)})
    return {"schema": "adaos.ui.component_projections.v1", "provenance": provenance,
            "field_types": contract["field_types"], "validation_index": {unit["id"]: unit["content"] for unit in units},
            "retrieval_units": units, "mappings": contract["mappings"], "fixtures": contract["fixtures"],
            "discovery_policy": contract["discovery_policy"],
            **({"semantic_surfaces": surface_contracts} if surface_contracts else {})}


def project_workspace_component_contract(version: str | None = None) -> dict[str, Any]:
    paths = (_workspace_contract_path(version), CONTRACT_PATH.with_name("ui.component_contract.v1.schema.json"),
             CONTRACT_PATH.with_name("webui.semantic.v2.schema.json"), CONTRACT_PATH.with_name("builder.semantic_prototype_candidate.v2.schema.json"),
             CONTRACT_PATH.with_name("builder.prototype_brief.v1.schema.json"), CONTRACT_PATH.with_name("webui.v1.schema.json"))
    return copy.deepcopy(_workspace_projection_cached(*(path.read_text(encoding="utf-8") for path in paths)))


def workspace_component_projection_for_source(source_digest: str) -> dict[str, Any] | None:
    for version, path in _RETAINED_WORKSPACE_CONTRACTS.items():
        declaration = json.loads(path.read_text(encoding="utf-8"))
        if canonical_payload_digest(declaration) == source_digest:
            return project_workspace_component_contract(version)
    return None


@lru_cache(maxsize=8)
def _workspace_projection_cached(content: str, schema: str, canonical_schema: str, candidate_schema: str,
                                 brief_schema: str, runtime_schema: str) -> dict[str, Any]:
    # Schema texts are part of the key, not merely the declaration's version.
    return project_component_contract(_validated_source(content, schema))


def component_family_projections(workspace_version: str | None = None) -> list[dict[str, Any]]:
    """No duplicate component IDs: cross-family mappings reference realizations."""
    projections = [project_component_contract(), project_workspace_component_contract(workspace_version)]
    units = [unit for projection in projections for unit in projection["retrieval_units"]]
    by_id = {unit["id"]: unit for unit in units}
    if len(units) != len(by_id):
        raise ValueError("component_contract.family_component_duplicate")
    for projection in projections:
        for unit in projection["retrieval_units"]:
            for identity in unit["dependencies"]:
                target = by_id.get(identity)
                if target is None:
                    raise ValueError("component_contract.family_dependency_unresolved:" + identity)
                if target["provenance"] != unit["provenance"]:
                    realization = unit["content"].get("realizations", {}).get(identity)
                    # A required dependency can be referenced by a mapping or
                    # by the family carrier. Resolve the actual declaration,
                    # never infer ownership from a string prefix.
                    if not realization or realization["owner"] != target["provenance"]["contract_id"]:
                        raise ValueError("component_contract.family_dependency_owner:" + identity)
    return projections


COMPONENT_FAMILY_SET_SCHEMA = "adaos.ui.component_family_set.v1"


def component_family_snapshot(workspace_version: str | None = None) -> dict[str, Any]:
    """A selected context graph, not a new component declaration.

    Units keep their original locator, owner, version and content. A run pins
    the union and the requested dependency closure, so a retry cannot use a
    different family revision. The existing single-family snapshot is unchanged.
    """
    projections = component_family_projections(workspace_version)
    families = [copy.deepcopy(projection["provenance"]) for projection in projections]
    applicability = families[0]["applicability"]
    if any(item["applicability"] != applicability for item in families):
        raise ValueError("component_contract.family_applicability_conflict")
    provenance = {
        "owner": families[0]["owner"], "contract_id": "ui.component_family_selection",
        "version": "1.0.0", "projection_version": "1", "applicability": applicability,
        "source_digest": canonical_payload_digest(families), "families": families,
    }
    return {
        "schema": COMPONENT_FAMILY_SET_SCHEMA, "provenance": provenance,
        "retrieval_units": [copy.deepcopy(unit) for projection in projections for unit in projection["retrieval_units"]],
        "discovery_policy": {projection["provenance"]["contract_id"]: projection["discovery_policy"] for projection in projections},
    }


def admitted_workspace_surface_refs(brief: Mapping[str, Any] | None) -> set[str]:
    """Ordinary renderer capability selection is not a functional-surface grant."""
    interface = (brief or {}).get("interface_context") or {}
    layout = interface.get("layout") or {}
    if "functional_surface_refs" in interface:
        selected = set(interface["functional_surface_refs"])
    elif isinstance(layout, Mapping) and (isinstance(layout.get("workspace"), Mapping) or isinstance(layout.get("activity"), Mapping)):
        # The reviewed composition is itself an opt-in workspace profile.
        selected = set(interface.get("capability_refs") or []) - WORKSPACE_EXPLICIT_SURFACES
    else:
        return set()
    version=workspace_profile_version(selected,activity=layout.get("activity") or False, composition=layout.get("workspace"))
    return selected.intersection(load_workspace_component_contract(version)["surface_mappings"])


def snapshot_family_sources(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Verify a mixed context graph without creating a synthetic family owner."""
    provenance = snapshot["provenance"]
    if snapshot.get("schema") != COMPONENT_FAMILY_SET_SCHEMA:
        if any(unit["provenance"] != provenance for unit in snapshot["retrieval_units"]):
            raise ValueError("component_contract.projection_unit_source_conflict")
        return [provenance]
    families = provenance.get("families") or []
    family_ids = [family["contract_id"] for family in families]
    if (len(families) < 2 or len(family_ids) != len(set(family_ids))
            or provenance.get("source_digest") != canonical_payload_digest(families)
            or any(family["applicability"] != provenance.get("applicability") for family in families)
            or any(family["owner"] != provenance.get("owner") for family in families)
            or set(snapshot["discovery_policy"]) != set(family_ids)):
        raise ValueError("component_contract.invalid_family_set")
    units = snapshot["retrieval_units"]
    ids = {unit["id"] for unit in units}
    if (len(ids) != len(units)
            or any(unit["provenance"] not in families or set(unit["dependencies"]) - ids for unit in units)
            or {unit["provenance"]["contract_id"] for unit in units} != set(family_ids)):
        raise ValueError("component_contract.invalid_family_set_units")
    return families


def component_context_for_workspace(brief: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Project model facts only for an explicitly accepted workspace profile."""
    interface = ((brief or {}).get("interface_context") or {})
    layout = interface.get("layout") or {}
    composition = layout.get("workspace") if isinstance(layout, Mapping) else None
    activity = layout.get("activity") if isinstance(layout, Mapping) else None
    surfaces = admitted_workspace_surface_refs(brief)
    if not surfaces and not isinstance(composition, Mapping) and not isinstance(activity, Mapping):
        return None
    version = workspace_profile_version(surfaces, activity=activity if isinstance(activity, Mapping) else False,
                                        composition=composition)
    declaration = load_workspace_component_contract(version)
    snapshot = component_family_snapshot(version)
    # Retain the existing resource family because a mixed document may also
    # use ordinary resource views. Add only the needed workspace mapping units.
    roots = (set() if interface.get("functional_only") else {
        unit["id"] for unit in snapshot["retrieval_units"]
        if unit["provenance"]["contract_id"] == "ui.collection_editor"})
    mapping_ids = {declaration["surface_mappings"][ref]["mapping_id"] for ref in surfaces}
    if isinstance(composition, Mapping):
        # layout.group carries the explicitly declared mode/peer context.
        roots.add("layout.group")
        if composition.get("groups"):
            mapping_ids.add("workspace.group")
        if composition.get("mode_switcher"):
            mapping_ids.add("workspace.mode")
        if composition.get("compact_peers"):
            mapping_ids.add("workspace.compact_peers")
    if isinstance(activity, Mapping):
        roots.add("layout.group")
        mapping_ids.add("workspace.activity_" + activity["kind"])
    known = {unit["id"] for unit in snapshot["retrieval_units"]}
    roots.update(ref for mapping in declaration["mappings"] if mapping["id"] in mapping_ids
                 for ref in mapping["required"] if ref in known)
    from adaos.services.contract_context_admission import dependency_closure
    required = dependency_closure(snapshot, sorted(roots))
    pin = {"snapshot_digest": canonical_payload_digest(snapshot), "required_ids": required,
           "family_sources": copy.deepcopy(snapshot["provenance"]["families"])}
    return {"snapshot": snapshot, "required_ids": required, "pin": pin}


def retained_collection_contract(provenance: Any) -> dict[str, Any] | None:
    """Only an exact shipped, previously qualified declaration is compatible."""
    if not isinstance(provenance, Mapping) or provenance.get("contract_id") != "ui.collection_editor":
        return None
    path = _RETAINED_COLLECTION_CONTRACTS.get(provenance.get("version"))
    if not path:
        return None
    declaration = _validated_source(path.read_text(encoding="utf-8"),
                                    CONTRACT_PATH.with_name("ui.component_contract.v1.schema.json").read_text(encoding="utf-8"))
    projected = project_component_contract(declaration)
    return copy.deepcopy(declaration) if projected["provenance"] == provenance else None


@contextmanager
def component_contract_for_webui(webui: Mapping[str, Any]):
    """Recompile a verified old artifact under its exact retained profile.

    A new workspace cannot silently adopt the old collection declaration
    which did not qualify scoped List/Cards selection.
    """
    meta = webui.get("ui", {}).get("application", {}).get("desktop", {}).get("pageSchema", {}).get("meta", {}).get("builder", {})
    declared = meta.get("component_contract")
    retained = retained_collection_contract(declared)
    if retained and not meta.get("workspace_component_contract"):
        with component_contract_scope(retained) as projection:
            yield projection
    else:
        yield project_component_contract()


def semantic_realization_choices() -> dict[str, Any]:
    contract = load_component_contract()
    return {
        "contract_id": contract["contract_id"],
        "version": contract["version"],
        "source_digest": canonical_payload_digest(contract),
        "mappings": {
            mapping["id"]: {
                **mapping["choice"],
                "applies_to": mapping["source_roles"],
                "alternatives": mapping["alternatives"],
                "preserve": mapping["obligations"],
            }
            for mapping in contract["mappings"]
            if "choice" in mapping
        },
    }


def component_registration_types(value: Mapping[str, Any] | None = None) -> str:
    projection = project_component_contract(value)
    lines = ["// Generated by scripts/generate_ui_component_contract.py; do not edit.",
             "import type { WidgetRegistryEntry, WidgetRegistryOwnership } from './page-widget-extension'", ""]
    components = list(projection["validation_index"].values())
    contract = validate_component_contract(value) if value is not None else load_component_contract()
    for item in components:
        lines.append(f"import {{ {item['implementation']} }} from '{item['module']}'")
    def ts_type(schema: Mapping[str, Any]) -> str:
        if "type" not in schema and ("oneOf" in schema or "anyOf" in schema):
            return " | ".join(ts_type(member) for member in schema.get("oneOf", schema.get("anyOf", [])))
        if "enum" in schema:
            return " | ".join(json.dumps(item) for item in schema["enum"])
        kind = schema.get("type")
        if isinstance(kind, list):
            return " | ".join(ts_type({"type": member}) for member in kind)
        if kind == "object":
            required = set(schema.get("required") or [])
            if not schema.get("properties"):
                additional = schema.get("additionalProperties")
                return "Record<string, " + (ts_type(additional) if isinstance(additional, Mapping) else "unknown") + ">"
            return "{ " + "; ".join(f"{name}{'' if name in required else '?'}: {ts_type(prop)}" for name, prop in schema["properties"].items()) + " }"
        if kind == "array":
            return "readonly (" + ts_type(schema["items"]) + ")[]"
        if kind in {"string", "boolean", "number", "null"}:
            return kind
        raise ValueError("component_contract.input_type_not_supported")
    for name, shape in contract["input_shapes"].items():
        if name == "ContractListMetadata":
            shape = runtime_list_metadata_shape(shape)
        lines.append("export type " + name + " = " + ts_type(shape))
    lines.extend(["", "export const COMPONENT_CONTRACT_PROVENANCE = " + json.dumps(projection["provenance"], separators=(",", ":")) + " as const", "",
                  "export type ContractWidgetType = " + " | ".join(repr(item["id"]) for item in components),
                  "export type ContractWidgetInputs = {"])
    for item in components:
        types = {"array": "readonly unknown[]", "boolean": "boolean", "string": "string", "number": "number", "object": "Record<string, unknown>"}
        refs = contract["shape_refs"].get(item["id"], {})
        props = "; ".join(f"{name}{'' if name in item['required_inputs'] else '?'}: {('readonly ' + refs[name] + '[]') if name in refs else types[kind]}" for name, kind in item["properties"].items())
        lines.append(f"  '{item['id']}': {{ {props} }}")
    lines.extend(["}", "", "export const CONTRACT_WIDGET_OWNERSHIP: Record<ContractWidgetType, WidgetRegistryOwnership> = {"])
    for item in components:
        lines.append(f"  '{item['id']}': {{ owner: '{projection['provenance']['owner']}', classification: 'generic', loading: '{item['loading']}' }},")
    lines.extend(["}", "", "export const CONTRACT_WIDGET_REGISTRY: Record<ContractWidgetType, WidgetRegistryEntry> = {"])
    for item in components:
        lines.append(f"  '{item['id']}': {{ component: {item['implementation']} }},")
    lines.append("}")
    if value is None:
        # Some renderers are registered by an existing generic/compatibility
        # owner. Verify their registration and expose typed family inputs,
        # rather than creating duplicate registry entries or eager imports.
        workspace = project_workspace_component_contract()
        entries = list(workspace["validation_index"].values())
        # The runtime consumes the union of compatible optional presentation
        # inputs. Keep the default 1.3 provenance/registration pinned.
        compatible_inputs = project_workspace_component_contract("1.9.0")["validation_index"]
        lines.extend(["", "export const WORKSPACE_COMPONENT_CONTRACT_PROVENANCE = " + json.dumps(workspace["provenance"], separators=(",", ":")) + " as const",
                      "export const WORKSPACE_CONTRACT_REGISTRATION = " + json.dumps({item["id"]: {
                          key: item[key] for key in ("implementation", "module", "loading", "registration")
                      } for item in entries}, separators=(",", ":")) + " as const",
                      "export type WorkspaceContractWidgetInputs = {"])
        for item in entries:
            props = "; ".join(f"{name}?: {types[kind]}" for name, kind in {**item["properties"], **compatible_inputs[item["id"]]["properties"]}.items())
            lines.append(f"  '{item['id']}': {{ {props} }}")
        lines.append("}")
    return "\n".join([*lines, ""])


def discovery_policy_text(*, available: bool | None) -> str:
    policy = load_component_contract()["discovery_policy"]
    if available is False:
        return policy["inline"] + " No retrieval tools are available. " + policy["unavailable"]
    return " ".join([policy["inline"], policy["known_locator"], policy["unknown_identity"], policy["unavailable"],
        "If retrieval tools are supplied, " if available is None else "",
        "Read only relevant missing rules; do not reread inline facts without a conflict. "
        "For Prototype guidance pass library_digest as expected_digest; known ids can be read directly in batches of 1–8. "
        "Do not search for an id already listed. Retrieval is read-only and cannot change project state."])


def _workspace_projection_for_runtime(declared: Any) -> dict[str, Any] | None:
    if not isinstance(declared, Mapping):
        return None
    version = declared.get("version")
    if not isinstance(version, str) or (version != "1.3.0" and version not in _RETAINED_WORKSPACE_CONTRACTS):
        return None
    projection = project_workspace_component_contract(version)
    expected = projection["provenance"]
    if declared == expected:
        return projection
    if version not in _RETAINED_WORKSPACE_CONTRACTS:
        return None

    # These hashes identify the compiler's authoring grammars. A retained
    # executable can keep them when the owned renderer declaration is exact.
    grammar_keys = {"semantic_surface_grammar_digest", "workspace_composition_grammar_digest"}
    for key in grammar_keys:
        digest = declared.get(key)
        if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
            return None
    identity = {key: value for key, value in declared.items() if key not in grammar_keys}
    if identity == {key: value for key, value in expected.items() if key not in grammar_keys}:
        return projection
    return None


def component_contract_findings(webui: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Validate owned shapes, without claiming coverage of other renderers."""
    index = project_component_contract()["validation_index"]
    findings = []
    builder = webui.get("ui", {}).get("application", {}).get("desktop", {}).get("pageSchema", {}).get("meta", {}).get("builder", {})
    declared = builder.get("component_contract")
    retained = retained_collection_contract(declared)
    if declared is not None and declared != project_component_contract()["provenance"]:
        if retained and not builder.get("workspace_component_contract"):
            index = project_component_contract(retained)["validation_index"]
        else:
            findings.append({"code": "component.projection_snapshot_incompatible", "severity": "error", "path": "$.ui.application.desktop.pageSchema.meta.builder.component_contract", "message": "Rebuild this projection under a new explicit admission; retain the running snapshot."})
    declared_workspace = builder.get("workspace_component_contract")
    if declared_workspace is not None and retained:
        findings.append({"code": "component.workspace_base_profile_incompatible", "severity": "error",
                         "path": "$.ui.application.desktop.pageSchema.meta.builder.component_contract",
                         "message": "Workspace observation requires the admitted scoped collection family, not its retained legacy profile."})
    if declared_workspace is not None:
        workspace = _workspace_projection_for_runtime(declared_workspace)
        if workspace is None:
            findings.append({"code": "component.workspace_snapshot_incompatible", "severity": "error", "path": "$.ui.application.desktop.pageSchema.meta.builder.workspace_component_contract", "message": "Rebuild under the explicitly admitted workspace family; retain old snapshots."})
        else:
            index = {**index, **workspace["validation_index"]}
    interaction = builder.get("interaction_contract")
    if interaction is not None:
        expected = webui_interaction_identity()
        if interaction != expected:
            findings.append({
                "code": "component.interaction_contract_incompatible",
                "severity": "error",
                "path": "$.ui.application.desktop.pageSchema.meta.builder.interaction_contract",
                "message": "Rebuild the editable projection using development_validation.ui_patch.contract.interaction.",
                "expected": expected,
            })
    def visit(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            component = index.get(value.get("type")) if isinstance(value.get("type"), str) else None
            if component is not None and "id" in value:
                inputs = value.get("inputs") or {}
                for name in component["required_inputs"]:
                    if name not in inputs:
                        findings.append({"code": "component.required_input_missing", "severity": "error", "path": path + ".inputs." + name, "message": "Required by the owned component declaration."})
                for name, kind in component["properties"].items():
                    expected = {"type": kind}
                    if name in inputs and not Draft202012Validator(expected).is_valid(inputs[name]):
                        findings.append({"code": "component.input_shape_incompatible", "severity": "error",
                                         "path": path + ".inputs." + name, "expected": expected,
                                         "message": "Input disagrees with the owned component declaration."})
                for name, schema in component["input_shapes"].items():
                    if value.get("type") == "ui.list" and name == "meta":
                        schema = runtime_list_metadata_shape(schema)
                    if name in inputs and not Draft202012Validator({"type": "array", "items": schema}).is_valid(inputs[name]):
                        findings.append({"code": "component.item_shape_incompatible", "severity": "error", "path": path + ".inputs." + name, "message": "Item disagrees with the owned component declaration."})
            for key, child in value.items():
                if key == "value" and value.get("kind") == "static" and value.get("literal") is True:
                    continue  # data, not an executable widget tree
                visit(child, path + "." + str(key))
        elif isinstance(value, list):
            for number, child in enumerate(value):
                visit(child, f"{path}[{number}]")
    visit(webui, "$")
    return findings


def lowering_receipt(document: Mapping[str, Any], webui: Mapping[str, Any]) -> dict[str, Any]:
    """Retain source/member relations; lowering is not behavioral certification."""
    projection = project_component_contract()
    application = webui["ui"]["application"]
    from adaos.services.ui_widget_inputs import flatten_widgets
    widgets = flatten_widgets(application["desktop"]["pageSchema"]["widgets"])
    widgets = [*widgets, *[widget for modal in (application.get("modals") or {}).values()
                          for widget in flatten_widgets((modal.get("schema") or {}).get("widgets", []))]]
    by_id = {widget["id"]: widget for widget in widgets}
    mappings = {mapping["id"]: mapping for mapping in projection["mappings"]}
    rows = []
    def record(mapping_id: str, refs: list[str], members: list[dict[str, Any]]) -> None:
        declaration = mappings[mapping_id]
        realized = {member["ref"] for member in members}
        if not set(declaration["required"]) <= realized:
            raise ValueError("component.required_realization_missing:" + mapping_id)
        rows.append({"mapping_id": mapping_id, "relation": declaration["relation"], "source_refs": refs,
                     "required_members": members, "observable_obligations": declaration["obligations"],
                     **({"choice": declaration["choice"]} if "choice" in declaration else {}),
                     "status": "lowered_requires_independent_conformance"})
    for view in document["views"]:
        ref = "view:" + view["id"]
        widget = by_id.get(view["id"])
        if view["role"] == "collection" and view.get("presentation") == "table":
            if not widget or widget["type"] != "ui.table":
                raise ValueError("component.table_realization_missing:" + ref)
            record("collection.table", [ref], [{"ref": "ui.table", "widget_id": view["id"]}])
            presentation = (widget.get("inputs") or {}).get("collectionPresentation")
            if presentation is not None:
                record("collection.table.presentation", [ref], [
                    {"ref": "ui.table", "widget_id": view["id"], "alternative": presentation},
                ])
            if view.get("query_controls"):
                toolbar = by_id.get("queries-" + view["id"])
                if not toolbar or toolbar["type"] != "ui.queryToolbar":
                    raise ValueError("component.query_realization_missing:" + ref)
                record("collection.query", [ref, *["query:" + query["id"] for query in view["query_controls"]]],
                    [{"ref": "ui.table", "widget_id": view["id"]}, {"ref": "ui.queryToolbar", "widget_id": toolbar["id"]}])
        elif view["role"] == "collection" and view.get("presentation") in {"list", "cards"}:
            if not widget or widget["type"] != "ui.list":
                raise ValueError("component.list_realization_missing:" + ref)
            record("collection.list", [ref], [{"ref": "ui.list", "widget_id": view["id"]}])
        elif view["role"] == "editor":
            commands = [command for command in document["commands"] if command["view_ref"] == view["id"]]
            if not widget or widget["type"] != "ui.form":
                raise ValueError("component.editor_realization_missing:" + ref)
            record("editor.surface", [ref], [{"ref": "ui.form", "widget_id": view["id"], "alternative": view.get("surface", "inline")}])
            if commands:
                actions = [action for action in widget.get("actions") or [] if action.get("type") == "resourceOperation"]
                if any(action.get('id') not in {command['id'] for command in commands} for action in actions):
                    raise ValueError('component.command_effect_undeclared:' + ref)
                buttons = {button.get("id") for button in widget.get("inputs", {}).get("buttons", [])}
                def realized_actions(command):
                    operation = "update" if command["kind"] == "transition" else command["kind"]
                    payload = {key: "$event.values." + key for key in command.get("input_field_refs", [])}
                    payload.update(command.get("fixed_values") or {})
                    selection = widget.get("inputs", {}).get("selectedStateKey")
                    # Mutation identity is part of the source obligation, not
                    # merely an allowed parameter. Creates have no selected id.
                    record_id = "$state." + selection if isinstance(selection, str) and selection else None
                    return [action for action in actions if action.get("id") == command["id"]
                        and sum(item.get('id') == command['id'] for item in actions) == 1
                        and command["id"] in buttons and action.get("on") == "submit"
                        and action.get("params", {}).get("operation_id") == operation
                        and action.get("params", {}).get("context", {}).get("prototype_command_id") == command["id"]
                        and set(action.get('params', {})) <= {'operation_id', 'context', 'payload', 'record_id', 'expected_revision'}
                        and action.get('params', {}).get('context') == {'prototype_command_id': command['id'],
                            **({'guard_draft': '$event.values'} if command.get('guard') else {})}
                        and (('record_id' not in action.get('params', {})) if operation == 'create'
                             else record_id is not None and action.get('params', {}).get('record_id') == record_id)
                        and action.get('params', {}).get('expected_revision') == (
                            None if operation == 'create' else '$event.record.revision')
                        and action.get("target") == widget.get("dataSource", {}).get("resourceType")
                        and action.get("params", {}).get("payload", {}) == payload]
                coverage = []
                for command in commands:
                    matches = realized_actions(command)
                    members = [{"widget_id": widget["id"], "action_id": action["id"]} for action in matches]
                    # A row command may be an entry point composed with a
                    # primary submit command (N:1), not a duplicate mutation.
                    if not members and (command.get("exposure") or {}).get("placement") == "row_action":
                        submits = [other for other in commands if other["kind"] == command["kind"]
                            and (other.get("exposure") or {}).get("placement") == "editor_primary"
                            and command_obligations(other) == command_obligations(command)
                            and realized_actions(other)]
                        for candidate in widgets:
                            event = "click:" + command["id"]
                            sequence = [action for action in candidate.get("actions", []) if action.get("on") == event]
                            exposed = any(button.get("id") == command["id"] for button in candidate.get("inputs", {}).get("buttons", []))
                            selected = any(action.get("type") == "updateState"
                                and action.get("params", {}).get(widget.get("inputs", {}).get("selectedStateKey")) == "$event.id" for action in sequence)
                            from adaos.services.webui_contract import local_modal_opener_target
                            opened = view.get("surface", "inline") == "inline" or any(local_modal_opener_target(action)
                                and any(modal.get("id", key) == local_modal_opener_target(action)
                                    and any(item.get("id") == widget["id"] for item in modal.get("schema", {}).get("widgets", []))
                                    for key, modal in (application.get("modals") or {}).items()) for action in sequence)
                            if submits and exposed and selected and opened:
                                members.extend({"widget_id": candidate["id"], "event": event, "submit_command_id": other["id"],
                                    "composition": "editor_entry_point_to_mutation", "obligations": command_obligations(command)} for other in submits)
                    if not members:
                        raise ValueError("component.command_realization_missing:command:" + command["id"])
                    coverage.append({"source_ref": "command:" + command["id"], "members": members})
                record("editor.commands", [ref, *["command:" + command["id"] for command in commands]],
                    [{"ref": "ui.form", "widget_id": view["id"]},
                     {"ref": "client.resourceOperation", "command_ids": [action.get("id") for action in actions], "coverage": coverage},
                     {"ref": "provider.prototype", "resource_ref": view["resource_ref"]}])
    for command in document['commands']:
        exposure = command.get('exposure') or {}
        if exposure.get('placement') != 'row_action':
            continue
        editor_view = next(view for view in document['views'] if view['id'] == command['view_ref'])
        collections = [view for view in document['views'] if view['role'] == 'collection'
                       and view['resource_ref'] == editor_view['resource_ref']]
        expected = exposure.get('collection_view_ref')
        if expected is None and len(collections) == 1:
            expected = collections[0]['id']
        actual = [widget for widget in widgets if widget.get('id') in {view['id'] for view in collections}
                  and any(button.get('id') == command['id'] for button in widget.get('inputs', {}).get('buttons', []))]
        if expected is None or len(actual) != 1 or actual[0]['id'] != expected:
            raise ValueError('component.command_opener_owner_changed:command:' + command['id'])
        editor_widget = by_id[editor_view['id']]
        event = 'click:' + command['id']
        sequence = [action for action in actual[0].get('actions', []) if action.get('on') == event]
        selected_key = editor_widget.get('inputs', {}).get('selectedStateKey')
        selections = [index for index, action in enumerate(sequence) if action.get('type') == 'updateState'
                      and action.get('params', {}).get(selected_key) == '$event.id']
        from adaos.services.webui_contract import local_modal_opener_target
        openings = [index for index, action in enumerate(sequence) if local_modal_opener_target(action)
                    and any(local_modal_opener_target(action) == key
                            and any(widget.get('id') == editor_view['id'] for widget in modal.get('schema', {}).get('widgets', []))
                            for key, modal in (application.get('modals') or {}).items())]
        if (len(selections) != 1 or any(action.get('type') == 'resourceOperation' for action in sequence)
                or (editor_view.get('surface', 'inline') != 'inline'
                    and (len(openings) != 1 or selections[0] >= openings[0]))):
            raise ValueError('component.command_opener_context_invalid:command:' + command['id'])
        resource = next(row for row in document['resources'] if row['id'] == editor_view['resource_ref'])
        lock = resource.get('read_only_when') or {}
        button = next(row for row in actual[0]['inputs']['buttons'] if row['id'] == command['id'])
        if lock.get('operator') == 'not_equals' and (
                button.get('whenKey') != lock['field_ref']
                or canonical_payload_digest({'value': button.get('whenEquals')}) != canonical_payload_digest({'value': lock.get('value')})):
            raise ValueError('component.command_stored_lock_affordance_missing:command:' + command['id'])
        if actual[0]['type'] == 'ui.table':
            record('command.collection_opener', ['command:' + command['id'], 'view:' + expected,
                   'view:' + editor_view['id']], [{'ref': 'ui.table', 'widget_id': expected},
                   {'ref': 'ui.form', 'widget_id': editor_view['id']}])
    result = {"schema": "adaos.ui.contract_lowering_receipt.v1", "source": projection["provenance"], "relations": rows}
    workspace = _workspace_lowering_receipt(document, webui, by_id)
    if workspace is not None:
        result["workspace_family"] = workspace
    return result


def _workspace_lowering_receipt(document: Mapping[str, Any], webui: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    from .builder.semantic_result_viewer import result_child_refs, result_items, result_selected

    surfaces = [surface for surface in document.get("capability_surfaces") or [] if surface.get("capability_ref") != "visual.sitePreview"]
    composition = (document.get("layout") or {}).get("workspace")
    activity = (document.get("layout") or {}).get("activity")
    if not surfaces and not composition and not activity:
        return None
    projection = project_workspace_component_contract(workspace_profile_version(
        (surface["capability_ref"] for surface in surfaces), activity=activity or False, composition=composition))
    mappings = {item["id"]: item for item in projection["mappings"]}
    relations = []
    page = webui["ui"]["application"]["desktop"]["pageSchema"]

    def record(mapping_id, refs, members):
        declaration = mappings[mapping_id]
        if not set(declaration["required"]) <= {member["ref"] for member in members}:
            raise ValueError("component.workspace_required_realization_missing:" + mapping_id)
        relations.append({"mapping_id": mapping_id, "source_refs": refs, "required_members": members,
                          "observable_obligations": declaration["obligations"], "status": "lowered_requires_independent_conformance"})

    def widget_member(identifier, kind):
        widget = by_id.get(identifier)
        if not widget or widget.get("type") != kind:
            raise ValueError("component.workspace_widget_missing:" + identifier)
        return {"ref": kind, "widget_id": identifier}

    for surface in surfaces:
        identity, capability = surface["id"], surface["capability_ref"]
        contract = projection["semantic_surfaces"][capability]
        if surface.get("binding_mode") != "fixture" or surface.get("binding_contract") != contract["binding_contract"]:
            raise ValueError("component.workspace_binding_incompatible:" + identity)
        if capability == "ui.list":
            members = [widget_member(identity, "layout.group"), widget_member(identity + "-collection", "ui.list"),
                       widget_member(identity + "-inspection", "item.details"), {"ref": "client.local_state"}]
            collection, details = by_id[identity + "-collection"], by_id[identity + "-inspection"]
            cursor = collection.get("inputs", {}).get("selectedStateKey")
            if (not cursor or details.get("inputs", {}).get("selectedStateKey") != cursor
                    or details.get("inputs", {}).get("selectionMatch") != "exact"
                    or collection.get("actions") != [{"on": "select", "type": "updateState", "params": {cursor: "$event.id"}}]
                    or details.get("actions")):
                raise ValueError("component.workspace_inspection_authority_changed:" + identity)
            realized = [collection, details]
        elif capability == "ui.list.summary":
            members=[widget_member(identity,"layout.group"),widget_member(identity+"-summary","ui.list")]
            summary=by_id[identity+"-summary"]
            inputs=summary.get("inputs") or {}
            if (inputs.get("variant")!="summary" or summary.get("actions") or by_id[identity].get("actions")
                    or any(key in inputs for key in ("selectedStateKey","currentKey","disabledKey","buttons","reorder"))):
                raise ValueError("component.workspace_summary_authority_changed:"+identity)
            realized=[summary]
        elif capability == "visual.resultViewer":
            list_id = identity + "-collection"
            members = [widget_member(identity, "layout.group"), widget_member(list_id, "ui.list"), {"ref": "client.local_state"}]
            collection = by_id[list_id]
            cursor = collection.get("inputs", {}).get("selectedStateKey")
            children = {row["id"]: row for row in by_id[identity]["children"]}
            if (not cursor or by_id[identity].get("actions") or collection.get("actions") != [
                    {"on": "select", "type": "updateState", "params": {cursor: "$event.id"}}]):
                raise ValueError("component.workspace_result_selection_changed:" + identity)
            for item in result_items(surface):
                for ref in result_child_refs(item):
                    child = children.get(ref.removeprefix("surface:")) or {}
                    if child.get("visibleIf") != result_selected(cursor, item):
                        raise ValueError("component.workspace_result_association_changed:" + identity)
            realized = [collection]
        else:
            kind = "feedback.taskProgress" if capability == "feedback.nextDecision" else capability
            members = [widget_member(identity, kind)]
            realized = [by_id[identity]]
            if realized[0].get("actions"):
                raise ValueError("component.workspace_fixture_effect_not_admitted:" + identity)
            if capability=="item.details" and (realized[0].get("inputs",{}).get("fieldStack") is not True
                    or "selectedStateKey" in realized[0].get("inputs",{})):
                raise ValueError("component.workspace_fields_authority_changed:"+identity)
        for widget in realized:
            source = widget.get("dataSource") or {}
            if source.get("kind") != "static" or source.get("literal") is not True:
                raise ValueError("component.workspace_fixture_not_literal:" + identity)
        record(contract["mapping_id"], ["surface:" + identity], members)

    if composition:
        from .builder.semantic_workspace import workspace_member_widget_id

        for group in composition["groups"]:
            identifier = "workspace-group-" + group["id"]
            parent = widget_member(identifier, "layout.group")
            expected = [(workspace_member_widget_id(item["ref"]), item["slot"]) for item in group["members"]]
            direct_ids = {child_id for child_id, _ in expected}
            actual = [(widget["id"], widget.get("slot")) for widget in by_id[identifier].get("children") or []
                      if widget["id"] in direct_ids]
            if actual != expected:
                raise ValueError("component.workspace_group_membership_changed:" + group["id"])
            record("workspace.group", ["group:" + group["id"], *[item["ref"] for item in group["members"]]], [parent])
        if composition["mode_switcher"]:
            modes = composition["mode_switcher"]["modes"]
            control = widget_member("workspace-mode-switcher", "ui.actions")
            actions = by_id["workspace-mode-switcher"].get("actions") or []
            expected = {mode["id"] for mode in modes}
            if ({variant["id"] for variant in page["layout"].get("variants") or []} != expected
                    or {action.get("params", {}).get("workspace_mode") for action in actions} != expected
                    or any(action.get("type") != "updateState" or set(action.get("params", {})) != {"workspace_mode"} for action in actions)):
                raise ValueError("component.workspace_mode_realization_changed")
            record("workspace.mode", ["mode:" + mode["id"] for mode in modes], [control, {"ref": "client.local_state"}])
        if composition["compact_peers"]:
            if page["layout"].get("compactPeers", {}).get("id") != composition["compact_peers"]["id"]:
                raise ValueError("component.workspace_peer_realization_missing")
            record("workspace.compact_peers", ["peer:" + composition["compact_peers"]["id"]], [{"ref": "client.workspace_layout"}])
    if activity:
        from .builder.semantic_activity import moment_members, activity_uses_field_values, activity_text_slots, field_value_identity, _activity_copy, _render_message

        root = "activity-" + activity["id"]
        goal = widget_member(root + "-goal", "layout.group")
        members = [goal, {"ref": "client.workspace_layout"}]
        if by_id[goal["widget_id"]].get("inputs", {}).get("headingLevel") != 1:
            raise ValueError("component.activity_goal_hierarchy_missing")
        observation = activity["observation"]
        cursor = None
        states = {}
        if observation:
            step_id = root + "-steps"
            members.extend([widget_member(step_id, "ui.list"), {"ref": "client.local_state"}])
            stepper = by_id[step_id]
            cursor = stepper.get("inputs", {}).get("selectedStateKey")
            source = stepper.get("dataSource") or {}
            states = {row["moment_ref"]: row for row in observation["states"]}
            expected_rows = [(moment["id"], moment["id"] == observation["current_ref"],
                states[moment["id"]]["status"] == "completed", not states[moment["id"]]["eligible"])
                for moment in activity["moments"]]
            if (stepper.get("inputs", {}).get("variant") != "steps" or not cursor
                    or page["initialState"].get(cursor) != observation["initial_inspected_ref"]
                    or source.get("kind") != "static" or source.get("literal") is not True
                    or [(row["id"], row["current"], row["completed"], row["disabled"]) for row in source.get("value") or []] != expected_rows
                    or stepper.get("actions") != [{"id": "inspect", "on": "select", "type": "updateState", "params": {cursor: "$event.id"}}]):
                raise ValueError("component.activity_inspection_authority_changed")
        regions = {region["id"]: region for region in page["layout"]["regions"]}
        if (regions[activity["header_region_ref"]].get("placement") != {"band": "top", "order": 0}
                or regions[activity["focus_region_ref"]].get("placement") != {"band": "body", "order": 10}):
            raise ValueError("component.activity_placement_changed")
        if activity["companion_ref"]:
            companion = widget_member(root + "-companion", "layout.group")
            members.append(companion)
            companion_node = by_id[companion["widget_id"]]
            if (activity["companion_ref"].partition(":")[2] not in {child["id"] for child in companion_node.get("children") or []}
                    or companion_node.get("visibleIf") is not None
                    or regions[companion_node["area"]].get("placement") != {"band": "body", "order": 0}):
                raise ValueError("component.activity_companion_changed")
        for moment in activity["moments"]:
            identity = moment["id"]
            base = root + "-" + identity
            if (observation and not states[identity]["eligible"] and not moment["focal_refs"]
                    and activity.get("deferred_content")=="navigation_only"):
                if any(base+suffix in by_id for suffix in ("-heading","-focal","-supporting","-decision","-context")):
                    raise ValueError("component.activity_unavailable_content_invented")
                continue
            visible = (f"$state.{cursor} === '{identity}'" if states[identity]["eligible"] else "false") if observation else None
            heading = widget_member(base + "-heading", "layout.group")
            members.append(heading)
            heading_node=by_id[heading["widget_id"]]
            if heading_node.get("visibleIf") != visible:
                raise ValueError("component.activity_moment_inspection_changed")
            heading_inputs=heading_node.get("inputs") or {}
            advice=moment.get("advice")
            if advice is None:
                if any(key in heading_inputs for key in ("advice","advice_i18n")):
                    raise ValueError("component.activity_advice_invented:"+identity)
            else:
                surface_by_ref={"surface:"+row["id"]:row for row in surfaces}
                translations,parameters=_activity_copy(advice,surface_by_ref)
                spec=heading_inputs.get("advice_i18n") or {}
                values=[_render_message(value,parameters,locale) for locale,value in translations.items()] if parameters else list(translations.values())
                key=f"activity.{document['document_id']}.{activity['id']}.{heading_node['id']}.advice"
                if (spec.get("key")!=key or heading_inputs.get("advice") not in values or spec.get("fallback") not in translations.values()
                        or parameters and (spec.get("translations")!=translations or spec.get("dataParams")!=parameters)
                        or not parameters and (set(spec)!={"key","fallback"} or spec["fallback"]!=heading_inputs["advice"])):
                    raise ValueError("component.activity_advice_projection_changed:"+identity)
            for role, refs in moment_members(moment):
                decision = role == "decision.surface_refs"
                if not refs and not decision:
                    continue
                suffix = {"focal_refs": "focal", "supporting_refs": "supporting", "decision.surface_refs": "decision"}[role]
                member = widget_member(base + "-" + suffix, "layout.group")
                members.append(member)
                node = by_id[member["widget_id"]]
                expected_children = {"workspace-group-" + ref.partition(":")[2] if ref.startswith("group:") else ref.partition(":")[2] for ref in refs}
                expected_visibility = "false" if decision and observation and identity != observation["current_ref"] else visible
                if (node.get("visibleIf") != expected_visibility or node.get("actions")
                        or not expected_children <= {child["id"] for child in node.get("children") or []}):
                    raise ValueError("component.activity_member_projection_changed:" + identity)
        if activity_uses_field_values(activity):
            surface_by_ref={"surface:"+row["id"]:row for row in surfaces}
            step_rows={row["id"]:row for row in by_id[root+"-steps"]["dataSource"]["value"]} if observation else {}
            moments={row["id"]:row for row in activity["moments"]}
            for moment_ref,path,value in activity_text_slots(activity):
                if not any(field_value_identity(param["field"]) is not None for param in value.get("parameters") or []):
                    continue
                if path==".goal":
                    spec=by_id[root+"-goal"]["inputs"]["description_i18n"]
                elif path.startswith(".observation.states["):
                    index=int(path.partition("[")[2].partition("]")[0])
                    spec=step_rows[observation["states"][index]["moment_ref"]]["status_i18n"]
                elif path.endswith((".label",".caption")):
                    if not observation:continue  # no navigation in a single focus
                    spec=step_rows[moment_ref]["title_i18n" if path.endswith(".label") else "subtitle_i18n"]
                else:
                    moment=moments[moment_ref]
                    if (observation and not states[moment_ref]["eligible"] and not moment["focal_refs"]
                            and activity.get("deferred_content")=="navigation_only"):
                        continue  # the unavailable body has no runtime copy
                    decision=".decision." in path
                    node=by_id[root+"-"+moment_ref+("-decision" if decision else "-heading")]
                    spec=(node["title_i18n"] if path.endswith((".purpose",".question")) else
                          node["inputs"]["advice_i18n" if path.endswith(".advice") else "description_i18n"])
                translations,parameters=_activity_copy(value,surface_by_ref)
                if spec.get("translations")!=translations or spec.get("dataParams")!=parameters:
                    raise ValueError("component.activity_contextual_field_value_changed:"+path)
        record("workspace.activity_" + activity["kind"],
            ["activity:" + activity["id"], *["moment:" + row["id"] for row in activity["moments"]]], members)
        if activity.get("geometry"):
            geometry = activity["geometry"]
            declared_regions = {row["id"]: row for row in document["layout"]["regions"]}
            geometry_members = [{"ref": "client.workspace_layout"}]
            for ref in geometry["region_refs"]:
                for config in [page["layout"], *page["layout"].get("variants", [])]:
                    region = next((row for row in config["regions"] if row["id"] == ref), None)
                    if region is None:
                        continue
                    expected = {"minPx": declared_regions[ref]["min_px"], "preferredPx": declared_regions[ref]["preferred_px"],
                                "maxPx": declared_regions[ref]["max_px"], "resizable": True, "remember": True, "preferenceMode": "scoped"}
                    if any(region.get("size", {}).get(key) != value for key,value in expected.items()):
                        raise ValueError("component.activity_geometry_region_changed:" + ref)
            surface_by_ref = {"surface:" + row["id"]: row for row in surfaces}
            for ref in geometry["viewport_refs"]:
                source = surface_by_ref[ref]
                minimum = source["min_height_px"]
                member = widget_member(source["id"], "visual.workspacePreview")
                widget = by_id[source["id"]]
                expected = {"minPx": minimum, "preferredPx": max(420, minimum), "maxPx": 960, "remember": True, "preferenceMode": "scoped"}
                if widget.get("inputs") != {"viewportSize": expected} or widget.get("actions"):
                    raise ValueError("component.activity_geometry_viewport_changed:" + ref)
                geometry_members.append(member)
            record("workspace.activity_geometry", ["activity:" + activity["id"],
                *["region:" + ref for ref in geometry["region_refs"]], *geometry["viewport_refs"]], geometry_members)
    return {"source": projection["provenance"], "relations": relations}


def command_obligations(command: Mapping[str, Any]) -> dict[str, Any]:
    """Semantic obligations, independent of labels, tool ids and placements."""
    return {"kind": command["kind"], "view_ref": command["view_ref"],
        "inputs": sorted(set(command.get("input_field_refs") or [])),
        "fixed_effects": copy.deepcopy(command.get("fixed_values") or {}),
        "guard": copy.deepcopy(command.get("guard")), "confirmation": copy.deepcopy(command.get("confirmation")),
        "authority": copy.deepcopy(command.get("authority"))}


class CommandCompositionGap(ValueError):
    def __init__(self, command: Mapping[str, Any], candidates: list[Mapping[str, Any]]):
        self.findings = [{"code": "component.command_composition_incompatible", "source_ref": "command:" + command['id'],
            "candidate_refs": ["command:" + item['id'] for item in candidates],
            "obligations": command_obligations(command)}]
        super().__init__("component.command_composition_incompatible:command:" + command['id'])


def editor_entry_point_target(command: Mapping[str, Any], commands: list[Mapping[str, Any]]) -> str | None:
    """Only lossless N:1 compositions may replace a source mutation action."""
    if (command.get('exposure') or {}).get('placement') != 'row_action':
        return None
    candidates = [other for other in commands if other['id'] != command['id']
        and other.get('view_ref') == command.get('view_ref') and other.get('kind') == command.get('kind')
        and (other.get('exposure') or {}).get('placement') == 'editor_primary']
    if not candidates:
        return None
    matching = [other for other in candidates if command_obligations(other) == command_obligations(command)]
    if not matching:
        raise CommandCompositionGap(command, candidates)
    return matching[0]['id']


def contract_impact(previous: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    before, after = project_component_contract(previous), project_component_contract(current)
    old = {item["id"]: item for item in before["retrieval_units"]}
    new = {item["id"]: item for item in after["retrieval_units"]}
    affected = {identity for identity in set(old) | set(new)
                if old.get(identity, {}).get("content_digest") != new.get(identity, {}).get("content_digest")}
    global_dependencies = [key for key in ("discovery_policy", "projection_version", "applicability", "owner", "contract_id")
                           if previous.get(key) != current.get(key)]
    if global_dependencies:
        affected.update(set(old) | set(new))
    while True:
        expanded = affected | {item["id"] for item in [*before["retrieval_units"], *after["retrieval_units"]] if affected & set(item["dependencies"])}
        if expanded == affected:
            break
        affected = expanded
    return {"schema": "adaos.ui.contract_impact.v1", "previous": before["provenance"], "current": after["provenance"],
            "global_dependencies": global_dependencies,
            "affected_units": sorted(affected), "affected_mappings": sorted({item["id"] for item in [*before["mappings"], *after["mappings"]] if affected & set(item["required"])}),
            "projections": ["client.registration", "client.types", "core.validation", "builder.retrieval", "root.descriptors"],
            "fixtures": after["fixtures"] if affected else [],
            "requires_new_admission": before["provenance"] != after["provenance"] or bool(affected),
            "active_runs": "retain_pinned_snapshot"}
