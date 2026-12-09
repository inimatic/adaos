from adaos.ports.resource_registry import (
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    REGISTRY_READ_MODES,
)
from adaos.services.root_mcp.applications_plane import contracts as application_contracts
from adaos.services.root_mcp.subnet_registry_plane import contracts as subnet_contracts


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
