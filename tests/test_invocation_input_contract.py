"""The resolved tool declaration, not transport metadata, owns input types."""

import pytest

from adaos.domain.invocation import InvocationAdmissionError
from adaos.services.applications.invocation_execution import validate_component_input


def validate(schema, payload):
    validate_component_input({"tools": {"save": {"schema": {"input": schema}}}}, "save", payload)


def test_closed_input_contract_accepts_only_known_legacy_context_fields():
    schema = {
        "type": "object", "properties": {"value": {"type": "integer"}},
        "required": ["value"], "additionalProperties": False,
    }
    validate(schema, {"value": 7, "_meta": {}, "webspace_id": "desk", "node_id": "node"})
    with pytest.raises(InvocationAdmissionError, match="invalid_input.*additionalProperties"):
        validate(schema, {"value": 7, "undeclared": "private-value"})
    with pytest.raises(InvocationAdmissionError, match="invalid_input.*value:type"):
        validate(schema, {"value": "7"})


def test_referenced_contract_can_explicitly_type_a_routing_field():
    schema = {
        "$ref": "#/$defs/input",
        "$defs": {"input": {
            "type": "object", "properties": {"webspace_id": {"type": "integer"}},
            "required": ["webspace_id"], "additionalProperties": False,
        }},
    }
    validate(schema, {"webspace_id": 42, "_meta": {}})
    with pytest.raises(InvocationAdmissionError, match="invalid_input.*webspace_id:type"):
        validate(schema, {"webspace_id": "42"})


@pytest.mark.parametrize("schema", [
    {"properties": []},
    {"$ref": "https://example.invalid/remote-schema"},
])
def test_invalid_or_nonlocal_input_contract_is_not_accepted(schema):
    with pytest.raises(InvocationAdmissionError, match="binding_unavailable: input_schema_invalid"):
        validate(schema, {})


def test_diagnostic_does_not_expose_input_values_or_dynamic_map_keys():
    schema = {"type": "object", "properties": {
        "mapping": {"type": "object", "additionalProperties": {"type": "number"}},
    }}
    with pytest.raises(InvocationAdmissionError) as error:
        validate(schema, {"mapping": {"private-key": "private-value"}})
    assert error.value.to_dict() == {
        "code": "invalid_input", "reason": "input_schema_invalid:mapping:type",
    }


def test_undeclared_inputs_remain_compatible_and_changed_schema_is_not_cached_as_old():
    validate({}, {"legacy": "input"})
    validate({"type": "object", "properties": {"value": {"type": "string"}}}, {"value": "old"})
    with pytest.raises(InvocationAdmissionError, match="invalid_input.*value:type"):
        validate({"type": "object", "properties": {"value": {"type": "integer"}}}, {"value": "old"})
