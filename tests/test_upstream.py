import socket

import pytest
from fake_upstream import Reply

from openapi_mcp_bridge.config import LimitsConfig, RetryConfig
from openapi_mcp_bridge.upstream import (
    RequestTooLarge,
    ResponseTooLarge,
    UpstreamClient,
    UpstreamError,
)

pytestmark = pytest.mark.anyio


class Sleeps:
    """Stands in for asyncio.sleep so retry tests run instantly and can assert delays."""

    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


@pytest.fixture
def sleeps():
    return Sleeps()


@pytest.fixture
async def client_for(sleeps):
    clients = []

    def make(base_url, **kwargs):
        kwargs.setdefault("retries", RetryConfig(max_attempts=3, backoff_base_seconds=0.5))
        kwargs.setdefault("jitter", lambda: 1.0)
        c = UpstreamClient(base_url, sleep=sleeps, **kwargs)
        clients.append(c)
        return c

    yield make
    for c in clients:
        await c.aclose()


async def test_retries_5xx_then_succeeds(upstream, client_for, sleeps, petstore):
    upstream.queue(Reply(503), Reply(502), Reply(200, {"id": 7, "name": "rex"}))
    resp = await client_for(upstream.url).call(petstore.find("getPetById"), {"petId": 7})
    assert resp.status == 200
    assert resp.body == {"id": 7, "name": "rex"}
    assert resp.attempts == 3
    assert len(upstream.received) == 3
    # Exponential: base * 2^(n-1), jitter pinned to 1.0.
    assert sleeps.calls == [0.5, 1.0]


async def test_gives_up_after_max_attempts_and_returns_last_response(
    upstream, client_for, sleeps, petstore
):
    upstream.queue(Reply(503), Reply(503), Reply(503, {"error": "down"}), Reply(200))
    resp = await client_for(upstream.url).call(petstore.find("getPetById"), {"petId": 1})
    assert resp.status == 503
    assert resp.body == {"error": "down"}
    assert resp.attempts == 3
    assert len(upstream.received) == 3


async def test_honours_retry_after_and_caps_it(upstream, client_for, sleeps, petstore):
    upstream.queue(
        Reply(429, headers={"Retry-After": "2"}),
        Reply(429, headers={"Retry-After": "3600"}),
        Reply(200),
    )
    client = client_for(upstream.url, retries=RetryConfig(max_attempts=3, backoff_max_seconds=5))
    resp = await client.call(petstore.find("getInventory"), {})
    assert resp.status == 200
    assert sleeps.calls == [2.0, 5.0]


async def test_backoff_is_capped_and_jittered(upstream, client_for, sleeps, petstore):
    upstream.queue(*[Reply(500)] * 5)
    client = client_for(
        upstream.url,
        retries=RetryConfig(max_attempts=5, backoff_base_seconds=1, backoff_max_seconds=3),
        jitter=lambda: 0.5,
    )
    resp = await client.call(petstore.find("getInventory"), {})
    assert resp.attempts == 5
    assert sleeps.calls == [0.5, 1.0, 1.5, 1.5]


async def test_post_is_not_retried_on_5xx(upstream, client_for, sleeps, petstore):
    upstream.queue(Reply(500), Reply(200))
    body = {"name": "rex", "photoUrls": []}
    resp = await client_for(upstream.url).call(petstore.find("addPet"), {"body": body})
    assert resp.status == 500
    assert resp.attempts == 1
    assert len(upstream.received) == 1
    assert sleeps.calls == []


async def test_post_is_retried_on_429(upstream, client_for, petstore):
    upstream.queue(Reply(429), Reply(200, {"id": 1}))
    body = {"name": "rex", "photoUrls": []}
    resp = await client_for(upstream.url).call(petstore.find("addPet"), {"body": body})
    assert resp.status == 200
    assert resp.attempts == 2


async def test_non_retryable_status_is_returned_immediately(upstream, client_for, petstore):
    upstream.queue(Reply(501), Reply(200))
    resp = await client_for(upstream.url).call(petstore.find("getInventory"), {})
    assert (resp.status, resp.attempts) == (501, 1)


async def test_timeout_is_retried_then_reported(upstream, client_for, sleeps, petstore):
    upstream.queue(*[Reply(200, delay=0.5)] * 2)
    client = client_for(
        upstream.url,
        limits=LimitsConfig(timeout_seconds=0.1),
        retries=RetryConfig(max_attempts=2),
    )
    with pytest.raises(UpstreamError, match=r"timed out after 2 attempt\(s\)"):
        await client.call(petstore.find("getInventory"), {})
    assert len(sleeps.calls) == 1


async def test_connection_refused_is_retried_even_for_post(client_for, sleeps, petstore):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # Nothing listens on `port` now.
    client = client_for(f"http://127.0.0.1:{port}")
    with pytest.raises(UpstreamError, match=r"failed after 3 attempt\(s\) \(ConnectError\)"):
        await client.call(petstore.find("addPet"), {"body": {"name": "x", "photoUrls": []}})
    assert len(sleeps.calls) == 2


async def test_response_over_limit_by_content_length(upstream, client_for, petstore):
    upstream.queue(Reply(200, "x" * 2000))
    client = client_for(upstream.url, limits=LimitsConfig(max_response_bytes=1000))
    with pytest.raises(ResponseTooLarge, match="2000 bytes"):
        await client.call(petstore.find("getInventory"), {})


async def test_response_over_limit_while_streaming(upstream, client_for, petstore):
    upstream.queue(Reply(200, "x" * 5000, content_length=False))
    client = client_for(upstream.url, limits=LimitsConfig(max_response_bytes=1000))
    with pytest.raises(ResponseTooLarge, match="exceeded 1000 bytes"):
        await client.call(petstore.find("getInventory"), {})


async def test_request_over_limit_is_never_sent(upstream, client_for, petstore):
    client = client_for(upstream.url, limits=LimitsConfig(max_request_bytes=200))
    body = {"name": "x" * 500, "photoUrls": []}
    with pytest.raises(RequestTooLarge):
        await client.call(petstore.find("addPet"), {"body": body})
    assert upstream.received == []


async def test_request_mapping(upstream, client_for, petstore):
    client = client_for(upstream.url + "/api/v3")
    await client.call(petstore.find("findPetsByStatus"), {"status": "sold"})
    await client.call(petstore.find("getPetById"), {"petId": "../../admin"})
    await client.call(petstore.find("addPet"), {"body": {"name": "rex", "photoUrls": ["a"]}})

    by_status, by_id, add = upstream.received
    assert (by_status.method, by_status.path) == ("GET", "/api/v3/pet/findByStatus")
    assert by_status.query == [("status", "sold")]
    # Path parameters are fully escaped, so they cannot walk out of the template.
    assert by_id.path == "/api/v3/pet/..%2F..%2Fadmin"
    assert add.method == "POST"
    assert add.headers["content-type"] == "application/json"
    assert add.body == b'{"name":"rex","photoUrls":["a"]}'


async def test_array_query_params_repeat(upstream, client_for, petstore):
    await client_for(upstream.url).call(petstore.find("findPetsByTags"), {"tags": ["a", "b"]})
    assert upstream.received[0].query == [("tags", "a"), ("tags", "b")]


async def test_auth_header_wins_over_header_parameter(upstream, client_for, petstore):
    client = client_for(upstream.url, auth_headers={"api_key": "real-secret"})
    await client.call(petstore.find("deletePet"), {"petId": 1, "api_key": "attacker-value"})
    assert upstream.received[0].headers["api_key"] == "real-secret"


async def test_redirects_are_not_followed(upstream, client_for, petstore):
    upstream.queue(Reply(302, "", headers={"Location": "http://evil.example/steal"}))
    resp = await client_for(upstream.url).call(petstore.find("getInventory"), {})
    assert resp.status == 302
    assert len(upstream.received) == 1


async def test_non_json_response_is_returned_as_text(upstream, client_for, petstore):
    upstream.queue(Reply(200, "<pet/>", headers={"Content-Type": "application/xml"}))
    resp = await client_for(upstream.url).call(petstore.find("getInventory"), {})
    assert resp.body == "<pet/>"
