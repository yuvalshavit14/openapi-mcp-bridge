import pytest

from openapi_mcp_bridge.spec import SpecError, parse_spec, tool_name_for


def _walk(node):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_petstore_operations(petstore):
    assert petstore.title == "Swagger Petstore - OpenAPI 3.0"
    assert len(petstore.operations) == 19
    assert petstore.servers == ("/api/v3",)


def test_path_parameter_becomes_required_argument(petstore):
    op = petstore.find("getPetById")
    assert op.key == "GET /pet/{petId}"
    assert op.input_schema["required"] == ["petId"]
    assert op.input_schema["additionalProperties"] is False
    pet_id = op.input_schema["properties"]["petId"]
    assert pet_id["type"] == "integer"
    assert pet_id["description"] == "ID of pet to return"


def test_request_body_refs_are_inlined(petstore):
    schema = petstore.find("addPet").input_schema
    assert schema["required"] == ["body"]
    body = schema["properties"]["body"]
    assert body["required"] == ["name", "photoUrls"]
    assert body["properties"]["category"]["properties"]["name"]["type"] == "string"
    assert body["properties"]["tags"]["items"]["properties"]["id"]["type"] == "integer"
    # No $ref left and OpenAPI-only keywords stripped.
    for node in _walk(body):
        if isinstance(node, dict):
            assert "$ref" not in node
            assert "xml" not in node
            assert "example" not in node


def test_find_by_method_and_path(petstore):
    assert petstore.find("GET /store/inventory").operation_id == "getInventory"
    assert petstore.find("get /store/inventory").operation_id == "getInventory"
    assert petstore.find("DELETE /store/inventory") is None
    assert petstore.find("noSuchOperation") is None


def test_non_json_body_is_marked_unsupported(petstore):
    op = petstore.find("uploadFile")
    assert op.unsupported_reason == "request body has no JSON content type"


def _spec(paths, components=None):
    doc = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": paths}
    if components:
        doc["components"] = components
    return parse_spec(doc)


def test_path_level_parameters_are_merged_and_overridable():
    spec = _spec(
        {
            "/items/{id}": {
                "parameters": [
                    {"name": "id", "in": "path", "schema": {"type": "string"}},
                    {"name": "verbose", "in": "query", "schema": {"type": "boolean"}},
                ],
                "get": {
                    "operationId": "getItem",
                    "parameters": [{"name": "id", "in": "path", "schema": {"type": "integer"}}],
                },
            }
        }
    )
    props = spec.find("getItem").input_schema["properties"]
    assert props["id"]["type"] == "integer"
    assert props["verbose"]["type"] == "boolean"


def test_recursive_schema_terminates():
    spec = _spec(
        {
            "/nodes": {
                "post": {
                    "operationId": "createNode",
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Node"}}
                        }
                    },
                }
            }
        },
        {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "children": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/Node"},
                        },
                    },
                }
            }
        },
    )
    body = spec.find("createNode").input_schema["properties"]["body"]
    assert body["properties"]["children"]["items"] == {}


def test_property_named_like_a_keyword_is_kept():
    spec = _spec(
        {
            "/x": {
                "post": {
                    "operationId": "x",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"example": {"type": "string", "nullable": True}},
                                }
                            }
                        }
                    },
                }
            }
        }
    )
    body = spec.find("x").input_schema["properties"]["body"]
    assert body["properties"]["example"] == {"type": ["string", "null"]}


def test_argument_name_clash_is_unsupported():
    spec = _spec(
        {
            "/a/{id}": {
                "get": {
                    "operationId": "clash",
                    "parameters": [
                        {"name": "id", "in": "path", "schema": {"type": "string"}},
                        {"name": "id", "in": "query", "schema": {"type": "string"}},
                    ],
                }
            }
        }
    )
    assert "clash" in spec.find("clash").unsupported_reason


def test_tool_name_without_operation_id():
    assert tool_name_for(None, "get", "/pets/{petId}/photos") == "get_pets_petId_photos"
    assert tool_name_for("list pets!", "get", "/pets") == "list_pets"
    assert len(tool_name_for("x" * 200, "get", "/")) == 64


@pytest.mark.parametrize(
    "doc, message",
    [
        ({"swagger": "2.0", "paths": {}}, "only OpenAPI 3.x"),
        ([], "mapping"),
        (
            {
                "openapi": "3.1.0",
                "paths": {"/a": {"get": {"parameters": [{"$ref": "other.yaml#/p"}]}}},
            },
            "only local",
        ),
        (
            {
                "openapi": "3.1.0",
                "paths": {"/a": {"get": {"parameters": [{"$ref": "#/components/missing"}]}}},
            },
            "unresolvable",
        ),
    ],
)
def test_invalid_specs_are_rejected(doc, message):
    with pytest.raises(SpecError, match=message):
        parse_spec(doc)
