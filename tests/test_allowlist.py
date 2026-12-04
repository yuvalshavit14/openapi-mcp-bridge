import json

import pytest
from fake_upstream import Reply
from mcp import Client, MCPError

from openapi_mcp_bridge.config import AuthConfig, BridgeConfig
from openapi_mcp_bridge.server import Bridge
from openapi_mcp_bridge.tools import AllowlistError, select_tools
from openapi_mcp_bridge.upstream import UpstreamClient

ALLOW = ("findPetsByStatus", "getPetById", "GET /store/inventory", "addPet", "deletePet")


def names(selection):
    return [t.name for t in selection.tools]


def test_only_allowlisted_operations_are_exposed(petstore):
    selection = select_tools(petstore, ALLOW)
    assert names(selection) == [
        "findPetsByStatus",
        "getPetById",
        "getInventory",
        "addPet",
        "deletePet",
    ]
    assert len(petstore.operations) > len(selection.tools)


def test_duplicate_selectors_collapse(petstore):
    selection = select_tools(petstore, ["getPetById", "GET /pet/{petId}"])
    assert names(selection) == ["getPetById"]


def test_unknown_entries_fail_loudly(petstore):
    with pytest.raises(AllowlistError, match="getPetByID, PATCH /pet"):
        select_tools(petstore, ["getPetById", "getPetByID", "PATCH /pet"])


def test_empty_allowlist_is_an_error(petstore):
    with pytest.raises(AllowlistError, match="empty"):
        select_tools(petstore, [])


def test_unsupported_operation_cannot_be_allowlisted(petstore):
    with pytest.raises(AllowlistError, match="uploadFile: cannot be exposed"):
        select_tools(petstore, ["uploadFile"])


def test_read_only_keeps_only_get(petstore):
    selection = select_tools(petstore, ALLOW, read_only=True)
    assert names(selection) == ["findPetsByStatus", "getPetById", "getInventory"]
    assert selection.skipped_read_only == ("addPet", "deletePet")


def test_auth_header_is_not_exposed_as_an_argument(petstore):
    # deletePet declares an `api_key` header parameter. When that header carries
    # our credential, the caller must not be able to see or set it.
    without_auth = select_tools(petstore, ["deletePet"]).tools[0]
    assert "api_key" in without_auth.operation.input_schema["properties"]

    with_auth = select_tools(petstore, ["deletePet"], auth_header="API_KEY").tools[0]
    assert "api_key" not in with_auth.operation.input_schema["properties"]
    assert [p.name for p in with_auth.operation.parameters] == ["petId"]


# End to end through an in-process MCP client.


@pytest.fixture
async def bridge(petstore, upstream):
    config = BridgeConfig(allow=ALLOW, auth=AuthConfig())
    client = UpstreamClient(upstream.url)
    yield Bridge(petstore, config, upstream=client)
    await client.aclose()


@pytest.mark.anyio
async def test_mcp_lists_only_allowlisted_tools(bridge):
    async with Client(bridge.build_server()) as client:
        result = await client.list_tools()
    tools = {t.name: t for t in result.tools}
    assert sorted(tools) == sorted(
        ["findPetsByStatus", "getPetById", "getInventory", "addPet", "deletePet"]
    )
    assert tools["getPetById"].annotations.read_only_hint is True
    assert tools["deletePet"].annotations.destructive_hint is True
    assert "[GET /pet/{petId}]" in tools["getPetById"].description


@pytest.mark.anyio
async def test_mcp_call_reaches_upstream(bridge, upstream):
    upstream.queue(Reply(200, {"id": 3, "name": "rex"}))
    async with Client(bridge.build_server()) as client:
        result = await client.call_tool("getPetById", {"petId": 3})
    assert not result.is_error
    assert json.loads(result.content[0].text) == {"status": 200, "body": {"id": 3, "name": "rex"}}
    assert upstream.received[0].path == "/pet/3"


@pytest.mark.anyio
async def test_mcp_blocks_operations_not_in_allowlist(bridge, upstream):
    async with Client(bridge.build_server()) as client:
        # deleteUser exists in the spec but is not allowlisted.
        with pytest.raises(MCPError, match="unknown tool: deleteUser"):
            await client.call_tool("deleteUser", {"username": "admin"})
    assert upstream.received == []


@pytest.mark.anyio
async def test_mcp_rejects_invalid_arguments_without_calling_upstream(bridge, upstream):
    async with Client(bridge.build_server()) as client:
        wrong_type = await client.call_tool("getPetById", {"petId": "abc"})
        extra = await client.call_tool("getPetById", {"petId": 1, "admin": True})
        missing = await client.call_tool("getPetById", {})
    assert (
        wrong_type.is_error
        and "petId: 'abc' is not of type 'integer'" in wrong_type.content[0].text
    )
    assert extra.is_error and "'admin' was unexpected" in extra.content[0].text
    assert missing.is_error and "'petId' is a required property" in missing.content[0].text
    assert upstream.received == []


@pytest.mark.anyio
async def test_mcp_marks_upstream_errors(bridge, upstream):
    upstream.queue(Reply(404, {"message": "Pet not found"}))
    async with Client(bridge.build_server()) as client:
        result = await client.call_tool("getPetById", {"petId": 999})
    assert result.is_error
    assert json.loads(result.content[0].text)["status"] == 404
