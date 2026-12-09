import pytest

from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    REGISTRY_CHANGE_KINDS,
    REGISTRY_READ_MODES,
)
from adaos.services.root_mcp.applications_plane import (
    _handle_list as _handle_application_list,
    contracts as application_contracts,
)
from adaos.services.root_mcp.subnet_registry_plane import (
    _handle_list as _handle_subnet_node_list,
    contracts as subnet_contracts,
)
from adaos.services.root_mcp.registry_read_schema import REGISTRY_READ_WITNESS_FIELDS
from adaos.services.root_mcp.registry_read import registry_change_batch_limit, registry_page_limit
from adaos.services.root_mcp_errors import RootMcpToolError


def test_root_mcp_registry_read_schemas_share_one_bounded_shape():
    applications = {item.id: item for item in application_contracts()}
    subnet = {item.id: item for item in subnet_contracts()}
    read_schemas = [
        applications["applications.list"].input_schema["properties"]["read"],
        applications["applications.show"].input_schema["properties"]["read"],
        subnet["subnet.nodes.list"].input_schema["properties"]["read"],
        subnet["subnet.nodes.show"].input_schema["properties"]["read"],
    ]
    normalized = [
        {key: value for key, value in schema.items() if key != "description"}
        for schema in read_schemas
    ]

    assert all(schema == normalized[0] for schema in normalized)
    cut = normalized[0]["properties"]["cut"]
    assert cut["required"] == ["authority_ref", "collection_ref", "token"]
    assert cut["properties"]["authority_ref"]["maxLength"] == MAX_REGISTRY_CUT_REF_LENGTH
    assert cut["properties"]["collection_ref"]["maxLength"] == MAX_REGISTRY_CUT_REF_LENGTH
    assert cut["properties"]["token"]["maxLength"] == MAX_REGISTRY_CUT_TOKEN_LENGTH
    assert normalized[0]["properties"]["mode"]["enum"] == list(REGISTRY_READ_MODES)
    for contract in (
        applications["applications.list"],
        subnet["subnet.nodes.list"],
    ):
        assert contract.input_schema["properties"]["cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH
    app_page = applications["applications.list"].output_schema["properties"]["result"]["properties"]["page"]
    subnet_page = subnet["subnet.nodes.list"].output_schema["properties"]["result"]["properties"]["page"]
    assert app_page["properties"]["next_cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH
    assert subnet_page["properties"]["next_cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH


def test_root_mcp_page_and_addressed_read_witnesses_share_one_shape():
    applications = {item.id: item for item in application_contracts()}
    subnet = {item.id: item for item in subnet_contracts()}
    app_page = applications["applications.list"].output_schema["properties"]["result"][
        "properties"]["page"]["properties"]
    subnet_page = subnet["subnet.nodes.list"].output_schema["properties"]["result"][
        "properties"]["page"]["properties"]
    app_page_required = applications["applications.list"].output_schema[
        "properties"]["result"]["properties"]["page"]["required"]
    subnet_page_required = subnet["subnet.nodes.list"].output_schema[
        "properties"]["result"]["properties"]["page"]["required"]
    app_show = applications["applications.show"].output_schema["properties"]["result"][
        "properties"]["registry"]["properties"]
    subnet_show = subnet["subnet.nodes.show"].output_schema["properties"]["result"][
        "properties"]["registry"]["properties"]

    for field in REGISTRY_READ_WITNESS_FIELDS:
        assert app_page[field] == subnet_page[field]
        assert app_page[field] == app_show[field] == subnet_show[field]
    # Application offset compatibility responses may omit the current-read
    # witness; Subnet pages always come from the cut-pinned registry provider.
    assert set(REGISTRY_READ_WITNESS_FIELDS).isdisjoint(app_page_required)
    assert set(REGISTRY_READ_WITNESS_FIELDS).issubset(subnet_page_required)
    assert app_show["resource_ref"] == subnet_show["resource_ref"]
    assert app_show["resource_revision"] == subnet_show["resource_revision"]


def test_root_mcp_registry_change_batches_share_bounded_envelope():
    applications = {item.id: item for item in application_contracts()}
    subnet = {item.id: item for item in subnet_contracts()}
    contracts = [applications["applications.changes"], subnet["subnet.nodes.changes"]]
    batches = [item.output_schema["properties"]["result"] for item in contracts]

    assert batches[0]["required"] == batches[1]["required"] == [
        "after", "next_cut", "changes", "has_more",
    ]
    for batch, contract in zip(batches, contracts, strict=True):
        assert batch["properties"]["changes"]["maxItems"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
        assert contract.input_schema["properties"]["limit"]["maximum"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
        assert contract.input_schema["properties"]["limit"]["default"] == DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS
    assert batches[0]["properties"]["changes"]["items"]["properties"]["revision"]["type"] == "integer"
    assert batches[1]["properties"]["changes"]["items"]["properties"]["revision"]["type"] == [
        "integer", "null",
    ]
    app_change = batches[0]["properties"]["changes"]["items"]
    subnet_change = batches[1]["properties"]["changes"]["items"]
    assert app_change["required"] == subnet_change["required"]
    assert {
        key: value for key, value in app_change["properties"].items() if key != "revision"
    } == {
        key: value for key, value in subnet_change["properties"].items() if key != "revision"
    }
    for batch in batches:
        fields = batch["properties"]["changes"]["items"]["properties"]
        assert fields["event_ref"]["maxLength"] == MAX_REGISTRY_EVENT_REF_LENGTH
        assert fields["resource_ref"]["maxLength"] == MAX_REGISTRY_RESOURCE_REF_LENGTH
        assert fields["kind"]["enum"] == list(REGISTRY_CHANGE_KINDS)

    app_show_ref = applications["applications.show"].output_schema["properties"]["result"][
        "properties"]["registry"]["properties"]["resource_ref"]
    subnet_show_ref = subnet["subnet.nodes.show"].output_schema["properties"]["result"][
        "properties"]["registry"]["properties"]["resource_ref"]
    assert app_show_ref["maxLength"] == subnet_show_ref["maxLength"] == MAX_REGISTRY_RESOURCE_REF_LENGTH


def test_root_mcp_registry_change_limit_has_one_strict_default_and_bound():
    assert registry_change_batch_limit({}) == DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS
    assert registry_change_batch_limit({"limit": 1}) == 1
    assert registry_change_batch_limit({"limit": MAX_REGISTRY_CHANGE_BATCH_ITEMS}) == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    for value in (None, True, 0, -1, MAX_REGISTRY_CHANGE_BATCH_ITEMS + 1, "10"):
        with pytest.raises(RootMcpToolError) as error:
            registry_change_batch_limit({"limit": value})
        assert error.value.code == "invalid_request"


def test_root_mcp_registry_page_limit_has_one_strict_default_and_bound():
    assert registry_page_limit({}) == DEFAULT_REGISTRY_PAGE_ITEMS
    assert registry_page_limit({"limit": 1}) == 1
    assert registry_page_limit({"limit": MAX_REGISTRY_PAGE_ITEMS}) == MAX_REGISTRY_PAGE_ITEMS
    for value in (None, True, 0, -1, MAX_REGISTRY_PAGE_ITEMS + 1, "10"):
        with pytest.raises(RootMcpToolError) as error:
            registry_page_limit({"limit": value})
        assert error.value.code == "invalid_request"


@pytest.mark.parametrize(
    ("handler", "arguments"),
    [
        (_handle_application_list, {"cursor": "", "limit": MAX_REGISTRY_PAGE_ITEMS + 1}),
        (_handle_subnet_node_list, {"limit": MAX_REGISTRY_PAGE_ITEMS + 1}),
    ],
)
def test_root_mcp_cut_bound_page_handlers_enforce_shared_limit(handler, arguments):
    with pytest.raises(RootMcpToolError) as error:
        handler(arguments, dry_run=False)
    assert error.value.code == "invalid_request"


def test_root_mcp_registry_pages_share_maximum_item_count():
    applications = {item.id: item for item in application_contracts()}
    subnet = {item.id: item for item in subnet_contracts()}
    app_list = applications["applications.list"]
    subnet_list = subnet["subnet.nodes.list"]

    assert app_list.input_schema["properties"]["limit"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert app_list.input_schema["properties"]["limit"]["default"] == DEFAULT_REGISTRY_PAGE_ITEMS
    assert app_list.output_schema["properties"]["result"]["properties"][
        "applications"
    ]["maxItems"] == MAX_REGISTRY_PAGE_ITEMS
    assert app_list.output_schema["properties"]["result"]["properties"][
        "page"
    ]["properties"]["returned"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert subnet_list.input_schema["properties"]["limit"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert subnet_list.input_schema["properties"]["limit"]["default"] == DEFAULT_REGISTRY_PAGE_ITEMS
    assert subnet_list.output_schema["properties"]["result"]["properties"][
        "nodes"
    ]["maxItems"] == MAX_REGISTRY_PAGE_ITEMS
    assert subnet_list.output_schema["properties"]["result"]["properties"][
        "page"
    ]["properties"]["returned"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
