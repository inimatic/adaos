"""Wire-shape conformance and semantic validation of the actual local spine."""
from copy import deepcopy
import json
from pathlib import Path

import jsonschema
import pytest
from referencing import Registry, Resource

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
import adaos.domain.invocation as invocation_domain
from adaos.domain.invocation import (
    FAILURE_CODES, InvocationAttempt, InvocationContractError, InvocationEnvelope, InvocationRequest,
)
from adaos.services.invocation_journal import InvocationObservation


ABI = Path(__file__).resolve().parents[1] / "src/adaos/abi"
NAMES = (
    "request", "envelope", "attempt", "attempt_projection", "context_projection",
    "context_ref", "launch_profile", "result", "reconciliation",
)
SCHEMAS = {name: json.loads((ABI / f"invocation.{name}.v1.schema.json").read_text(encoding="utf-8"))
           for name in NAMES}
REGISTRY = Registry().with_resources((schema["$id"], Resource.from_contents(schema)) for schema in SCHEMAS.values())
EXAMPLES = json.loads((ABI / "invocation.examples.v1.json").read_text(encoding="utf-8"))


def validate(name, value):
    jsonschema.Draft202012Validator(SCHEMAS[name], registry=REGISTRY).validate(value)


def test_all_local_invocation_abi_examples_are_strict_and_canonical():
    for schema in SCHEMAS.values():
        jsonschema.Draft202012Validator.check_schema(schema)
    assert set(SCHEMAS["attempt"]["properties"]["failure_code"]["enum"]) == FAILURE_CODES | {None}
    assert set(SCHEMAS["attempt"]["properties"]["outcome"]["enum"]) == {
        "started", "accepted", "completed", "failed", "cancelled", "outcome_unknown",
    }
    request = EXAMPLES["request"]
    validate("request", request["record"])
    decoded_request = InvocationRequest.from_mapping(request["record"])
    assert decoded_request.to_dict() == request["record"]
    assert canonical_payload_digest(decoded_request.to_dict()) == request["canonical_digest"]
    assert decoded_request.input_digest == canonical_payload_digest(request["input"])
    assert decoded_request.invocation_context_ref not in repr(decoded_request)
    claims = {
        key: value for key, value in decoded_request.to_dict().items()
        if key not in {"schema", "input_digest", "input_size_bytes"}
    }
    rebound = InvocationRequest.bind(arguments=request["input"], **claims)
    assert rebound.to_dict() == decoded_request.to_dict()
    unicode_input = {"z": "AdaOS\n🧭", "a": "slash / and quote \""}
    unicode_request = InvocationRequest.bind(arguments=unicode_input, **claims)
    assert unicode_request.input_digest == canonical_payload_digest(unicode_input)
    assert unicode_request.input_size_bytes == len(canonical_json_bytes(unicode_input))
    for example in EXAMPLES["envelopes"]:
        validate("envelope", example["record"])
        validate("context_projection", example["projection"])
        envelope = InvocationEnvelope.from_mapping(example["record"])
        assert envelope.to_dict() == example["record"]
        assert envelope.digest == example["canonical_digest"]
        assert envelope.projection() == example["projection"]
    attempt = EXAMPLES["attempt"]
    validate("attempt", attempt["record"])
    validate("attempt_projection", attempt["projection"])
    decoded_attempt = InvocationAttempt.from_mapping(attempt["record"])
    assert canonical_payload_digest(decoded_attempt.to_dict()) == attempt["canonical_digest"]
    assert decoded_attempt.projection() == attempt["projection"]
    envelope = InvocationEnvelope.from_mapping(EXAMPLES["envelopes"][0]["record"])
    result = InvocationObservation(
        envelope.projection(), decoded_attempt, envelope.control.deadline_at,
        supersedes_invocation_id=None, failure_reason=None,
    ).projection(now=decoded_attempt.finished_at)
    validate("result", result)
    assert result == EXAMPLES["result"]
    validate("context_ref", EXAMPLES["launch_receipt"])
    validate("launch_profile", EXAMPLES["launch_profile"])
    validate("result", EXAMPLES["result"])
    validate("reconciliation", {"schema": "adaos.invocation.reconciliation.v1", "state": "already_settled",
                                "reason": None, "observation": result})


def test_sdk_discovery_uses_the_same_invocation_result_abi():
    from adaos.sdk.core.exporter import _public_facade_symbols

    symbol = next(row for row in _public_facade_symbols("compact")
                  if row["name"] == "adaos.sdk.web.webspace_invocation_observe")
    assert symbol["output_schema"]["$ref"] == SCHEMAS["result"]["$id"]
    assert symbol["meta"]["runtime_support"]["sdk_ingress"] == "verified_local_desktop_subnet"
    assert symbol["meta"]["runtime_support"]["execution_or_mutation_authority"] is False
    validator = jsonschema.Draft202012Validator(symbol["output_schema"], registry=REGISTRY)
    validator.validate(EXAMPLES["result"])
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({**EXAMPLES["result"], "result": "private body"})


def test_scoped_placement_generation_roundtrips_with_private_envelope():
    record = deepcopy(EXAMPLES["envelopes"][0]["record"])
    record["authority"]["placement_generation"] = 20
    record["binding"]["provider"]["placement_generation"] = 12
    validate("envelope", record)
    envelope = InvocationEnvelope.from_mapping(record)
    assert envelope.to_dict() == record
    assert envelope.digest == canonical_payload_digest(record)
    assert envelope.application.placement_generation == 20
    assert envelope.binding.provider.placement_generation == 12
    assert envelope.projection() == EXAMPLES["envelopes"][0]["projection"]


@pytest.mark.parametrize("generation", [None, 0, "2", True])
def test_private_envelope_rejects_an_invalid_placement_generation(generation):
    record = deepcopy(EXAMPLES["envelopes"][0]["record"])
    record["authority"]["placement_generation"] = generation
    with pytest.raises(jsonschema.ValidationError):
        validate("envelope", record)
    with pytest.raises(InvocationContractError, match="placement generation"):
        InvocationEnvelope.from_mapping(record)


def test_private_and_public_invocation_contracts_are_not_interchangeable():
    envelope = deepcopy(EXAMPLES["envelopes"][0]["record"])
    envelope["arguments"] = {"raw": "must stay in its data plane"}
    with pytest.raises(jsonschema.ValidationError):
        validate("envelope", envelope)
    with pytest.raises(InvocationContractError):
        InvocationEnvelope.from_mapping(envelope)
    public = deepcopy(EXAMPLES["envelopes"][0]["projection"])
    public["principal"] = envelope["principal"]
    with pytest.raises(jsonschema.ValidationError):
        validate("context_projection", public)
    with pytest.raises(jsonschema.ValidationError):
        validate("attempt_projection", EXAMPLES["attempt"]["record"])
    with pytest.raises(jsonschema.ValidationError):
        validate("attempt", EXAMPLES["attempt"]["projection"])
    receipt = deepcopy(EXAMPLES["launch_profile"])
    receipt["invocation_context_ref"] = EXAMPLES["launch_receipt"]["invocation_context_ref"]
    with pytest.raises(jsonschema.ValidationError):
        validate("launch_profile", receipt)


def test_logical_provider_schema_does_not_accept_a_fabricated_room():
    example = next(item for item in EXAMPLES["envelopes"] if item["name"] == "logical_selected_edition_provider")
    record = deepcopy(example["record"])
    validate("envelope", record)
    provider = record["binding"]["provider"]
    assert provider["kind"] == "selected_application_edition"
    assert "webspace_id" not in provider and "selection_revision" not in provider
    provider["webspace_id"] = "fictional-room"
    with pytest.raises(jsonschema.ValidationError):
        validate("envelope", record)
    with pytest.raises(InvocationContractError):
        InvocationEnvelope.from_mapping(record)


@pytest.mark.parametrize("field,value", [
    ("input_size_bytes", 33 * 1024 * 1024),
    ("invocation_context_ref", "invalid-ref"),
    ("intent", "untrusted-authorize"),
    ("application_release_digest", "unqualified-version"),
])
def test_bad_normalized_request_never_becomes_an_admitted_identity(field, value):
    request = dict(EXAMPLES["request"]["record"], **{field: value})
    with pytest.raises(jsonschema.ValidationError):
        validate("request", request)
    with pytest.raises(InvocationContractError):
        InvocationRequest.from_mapping(request)


def test_request_binding_rejects_encoded_input_over_the_configured_byte_budget(monkeypatch):
    example = InvocationRequest.from_mapping(EXAMPLES["request"]["record"])
    claims = {
        key: value for key, value in example.to_dict().items()
        if key not in {"schema", "input_digest", "input_size_bytes"}
    }
    monkeypatch.setattr(invocation_domain, "_MAX_JSON_INPUT_BYTES", 8)
    with pytest.raises(InvocationContractError, match="request input exceeds size limit"):
        InvocationRequest.bind(arguments={"value": "0123456789"}, **claims)


def test_semantic_checks_are_stricter_than_wire_shape():
    bad = deepcopy(EXAMPLES["envelopes"][1]["record"])
    # Structurally valid, but this binding cannot confer a different
    # consumer's authority or target.
    bad["binding"]["provider"]["consumer_application_id"] = "other"
    validate("envelope", bad)
    with pytest.raises(InvocationContractError, match="consumer authority mismatch"):
        InvocationEnvelope.from_mapping(bad)
    bad = deepcopy(EXAMPLES["envelopes"][0]["record"])
    bad["target"]["operation_ref"] = "shared_reader.write"
    validate("envelope", bad)
    with pytest.raises(InvocationContractError, match="target/binding mismatch"):
        InvocationEnvelope.from_mapping(bad)
    bad = deepcopy(EXAMPLES["attempt"]["record"])
    bad["result_digest"] = None
    with pytest.raises(jsonschema.ValidationError):
        validate("attempt", bad)
    with pytest.raises(InvocationContractError):
        InvocationAttempt.from_mapping(bad)
