import io
import json

import pytest
from fake_upstream import Reply
from mcp import Client

from openapi_mcp_bridge.config import AuthConfig, BridgeConfig
from openapi_mcp_bridge.jsonlog import configure_logging
from openapi_mcp_bridge.redact import MASK, Redactor
from openapi_mcp_bridge.server import Bridge
from openapi_mcp_bridge.upstream import UpstreamClient


def test_sensitive_keys_are_masked_at_any_depth():
    r = Redactor()
    data = {
        "Authorization": "Bearer abc",
        "user": {"name": "dana", "Password": "hunter2", "x_upstream_token": "t"},
        "items": [{"api_key": "k1"}, {"id": 1}],
    }
    assert r.redact(data) == {
        "Authorization": MASK,
        "user": {"name": "dana", "Password": MASK, "x_upstream_token": MASK},
        "items": [{"api_key": MASK}, {"id": 1}],
    }


def test_input_is_not_mutated():
    data = {"password": "p", "nested": {"token": "t"}}
    Redactor().redact(data)
    assert data == {"password": "p", "nested": {"token": "t"}}


def test_extra_keys():
    r = Redactor(extra_keys=["email"])
    assert r.redact({"email": "a@b.c", "name": "x"}) == {"email": MASK, "name": "x"}


def test_known_secret_values_are_masked_inside_text():
    r = Redactor(secrets=["s3cr3t-value"])
    assert r.redact({"error": "rejected key s3cr3t-value for /pets"}) == {
        "error": f"rejected key {MASK} for /pets"
    }


def test_very_short_secrets_are_not_substituted_in_text():
    assert Redactor(secrets=["1"]).redact_text("id 1 of 10") == "id 1 of 10"


@pytest.mark.anyio
async def test_tool_call_logs_are_structured_and_redacted(petstore, upstream, monkeypatch):
    secret = "sk-live-0123456789"
    monkeypatch.setenv("PETSTORE_TOKEN", secret)
    config = BridgeConfig(
        allow=("addPet",),
        auth=AuthConfig(type="bearer", env="PETSTORE_TOKEN"),
    )
    out = io.StringIO()
    configure_logging(Redactor(secrets=[secret]), stream=out)

    upstream.queue(Reply(200, {"id": 1}))
    client = UpstreamClient(upstream.url, auth_headers=config.auth.headers())
    bridge = Bridge(petstore, config, upstream=client)
    body = {"name": f"pasted {secret} by mistake", "photoUrls": [], "password": "hunter2"}
    async with Client(bridge.build_server()) as mcp_client:
        result = await mcp_client.call_tool("addPet", {"body": body})
    await client.aclose()

    assert not result.is_error
    # The credential is passed through to the upstream API...
    assert upstream.received[0].headers["authorization"] == f"Bearer {secret}"

    # ...but never appears in the logs.
    text = out.getvalue()
    assert secret not in text
    assert "hunter2" not in text
    [entry] = [json.loads(line) for line in text.splitlines()]
    assert entry["event"] == "tool_call"
    assert entry["tool"] == "addPet"
    assert entry["method"] == "POST"
    assert entry["status"] == 200
    assert entry["outcome"] == "ok"
    assert entry["attempts"] == 1
    assert entry["args"]["body"]["name"] == f"pasted {MASK} by mistake"
    assert entry["args"]["body"]["password"] == MASK
