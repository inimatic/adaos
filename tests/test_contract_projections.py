import copy
import pytest
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.contract_projections import project_context_units, consume_context_units, publish_context_units, CONSUMERS
from adaos.services.root_mcp.descriptor_search import get_descriptor_item


def test_common_sdk_component_units_are_readable_with_identical_consumer_masks():
    projection = project_context_units(sdk_symbols=['adaos.sdk.resources.query', 'adaos.sdk.builder.semantic_ui.admit'])
    publication = publish_context_units(projection)
    required = ['ui.form', 'adaos.sdk.resources.query']
    consumers = [consume_context_units(projection, consumer=consumer, required_ids=required) for consumer in CONSUMERS]
    assert all(value == consumers[0] for value in consumers)
    assert publication['status'] == 'verified'
    sdk = next(unit for unit in projection['units'] if unit['id'].startswith('adaos.sdk.'))
    assert get_descriptor_item(**sdk['locator'])['item'] == sdk['content']
    with pytest.raises(ValueError, match='snapshot_incompatible'):
        get_descriptor_item(**{**sdk['locator'], 'expected_source_digest': 'sha256:' + '0' * 64})


def test_stale_projection_and_unadmitted_consumers_fail_before_reuse():
    projection = project_context_units()
    mutant = copy.deepcopy(projection)
    mutant['discovery_policy']['known_locator'] = 'changed without rebuild'
    with pytest.raises(ValueError, match='integrity_conflict'):
        consume_context_units(mutant, consumer='e2e', required_ids=['ui.form'])
    with pytest.raises(ValueError, match='consumer_mask_unknown'):
        consume_context_units(projection, consumer='unowned', required_ids=['ui.form'])


def _dependency_projection(edges, *, denied_id=None):
    projection = {"units": [
        {
            "id": unit_id,
            "dependencies": dependencies,
            "consumer_masks": ["e2e"] if unit_id == denied_id else ["builder.inline"],
        }
        for unit_id, dependencies in edges.items()
    ]}
    projection["projection_digest"] = canonical_payload_digest(projection)
    return projection


@pytest.mark.parametrize("roots,expected_closure,expected_units", [
    pytest.param([], [], [], id="empty-roots"),
    pytest.param(["z", "z"], ["a", "b", "z"], ["z", "a", "b"], id="cyclic-closure-in-projection-order"),
])
def test_consume_context_units_preserves_closure_and_projection_order(roots, expected_closure, expected_units):
    projection = _dependency_projection({"z": ["b", "b"], "unrelated": [], "a": ["z", "a"], "b": ["a"]})

    result = consume_context_units(projection, consumer="builder.inline", required_ids=roots)

    assert result["required_closure"] == expected_closure
    assert [unit["id"] for unit in result["units"]] == expected_units


@pytest.mark.parametrize("consumer,corrupt_digest,missing_id,denied_id,expected_error", [
    pytest.param(
        "unowned", True, None, None, "context.consumer_mask_unknown", id="consumer-before-digest",
    ),
    pytest.param(
        "builder.inline", True, "leaf", None, "context.projection_integrity_conflict", id="digest-before-dependencies",
    ),
    pytest.param(
        "builder.inline", False, "root", None, "context.required_projection_missing", id="missing-root",
    ),
    pytest.param(
        "builder.inline", False, "leaf", "root", "context.required_projection_missing", id="dependencies-before-masks",
    ),
    pytest.param(
        "builder.inline", False, None, "leaf", "context.consumer_not_admitted", id="mask-on-transitive-dependency",
    ),
])
def test_consume_context_units_preserves_error_priority(consumer, corrupt_digest, missing_id, denied_id, expected_error):
    edges = {"root": ["middle"], "middle": ["leaf"], "leaf": []}
    if missing_id is not None:
        del edges[missing_id]
    projection = _dependency_projection(edges, denied_id=denied_id)
    if corrupt_digest:
        projection["projection_digest"] = "sha256:" + "0" * 64

    with pytest.raises(ValueError) as raised:
        consume_context_units(projection, consumer=consumer, required_ids=["root"])

    assert type(raised.value) is ValueError
    assert raised.value.args == (expected_error,)
