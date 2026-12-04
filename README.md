# openapi-mcp-bridge

[![CI](https://github.com/yuvalshavit14/openapi-mcp-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/yuvalshavit14/openapi-mcp-bridge/actions/workflows/ci.yml)

Expose an existing REST API to LLM agents as an [MCP](https://modelcontextprotocol.io) server,
using the OpenAPI 3 spec you already have. You choose which operations become tools; everything
else stays blocked.

## Why

Most companies already have a REST API with an OpenAPI spec. Writing an MCP server for it by hand
means re-describing every endpoint, and the quick way out (generating a tool for every operation)
hands an agent your `DELETE` endpoints along with your credentials.

This bridge sits in the middle:

```
MCP client  --stdio-->  openapi-mcp-bridge  --HTTPS-->  your API
                        allowlist, read-only mode,
                        arg validation, limits, retries,
                        redacted JSON logs
```

## Quickstart

Requires Python 3.10+. The example targets the public Swagger Petstore.

```sh
git clone https://github.com/yuvalshavit14/openapi-mcp-bridge
cd openapi-mcp-bridge
uv sync                                   # or: pip install .

export PETSTORE_API_KEY=special-key       # the Petstore demo key

# See what would be exposed, without starting anything
uv run openapi-mcp-bridge tools \
  --spec examples/petstore/openapi.yaml --config examples/petstore/bridge.yaml

# Run the MCP server on stdio
uv run openapi-mcp-bridge serve \
  --spec examples/petstore/openapi.yaml --config examples/petstore/bridge.yaml
```

```
upstream: https://petstore3.swagger.io/api/v3
read_only: false
tools (5):
  findPetsByStatus             GET /pet/findByStatus
  getPetById                   GET /pet/{petId}
  getInventory                 GET /store/inventory
  addPet                       POST /pet
  deletePet                    DELETE /pet/{petId}
```

The spec has 19 operations; only these 5 are reachable. Add `--read-only` and the list drops to
the three `GET`s.

To use it from an MCP client, register it as a stdio server. Most clients accept this shape:

```json
{
  "mcpServers": {
    "petstore": {
      "command": "openapi-mcp-bridge",
      "args": ["serve", "--spec", "/abs/path/openapi.yaml", "--config", "/abs/path/bridge.yaml"],
      "env": { "PETSTORE_API_KEY": "special-key" }
    }
  }
}
```

`openapi-mcp-bridge operations --spec <file>` lists every operation in a spec, which is handy
when writing the allowlist.

## Configuration

```yaml
base_url: https://petstore3.swagger.io/api/v3   # default: first absolute URL in spec `servers`

allow:                    # required; operationId or "METHOD /path"
  - findPetsByStatus
  - getPetById
  - GET /store/inventory
  - addPet
  - deletePet

read_only: false          # true (or --read-only) keeps GET operations only

auth:
  type: api_key           # none | bearer | api_key
  header: api_key         # api_key only; bearer always uses Authorization
  env: PETSTORE_API_KEY   # the secret is read from this variable

limits:
  timeout_seconds: 10     # per attempt
  max_request_bytes: 16384
  max_response_bytes: 524288

retries:
  max_attempts: 3         # including the first try
  backoff_base_seconds: 0.5
  backoff_max_seconds: 5

redact_keys: [email, phone]   # masked in logs, on top of the built-in list
```

Unknown keys are rejected, so a typo like `read_onyl: true` stops the server instead of being
ignored. Full example: [examples/petstore/bridge.yaml](examples/petstore/bridge.yaml).

## Security model

- **Deny by default.** Only allowlisted operations are listed or callable. Calling anything else
  returns an MCP error and nothing is sent upstream. Allowlist entries that match nothing in the
  spec are a startup error, so a renamed operation can't silently change what is exposed.
- **Read-only switch.** `read_only` drops every non-`GET` operation, whatever the allowlist says.
- **Arguments are validated** against the schema derived from the spec before any request is
  built. Unknown arguments are rejected. Path parameters are fully URL-encoded, so `../admin`
  can't escape the path template.
- **Credentials stay out of the model's reach.** The secret comes from an environment variable
  and is added as a header on the way out. It is not part of any tool schema, and a spec-declared
  header with the same name (or `Authorization`, `Cookie`, `Host`, ...) is removed from the tool
  arguments. Redirects are not followed, so the credential can't be forwarded to another host.
- **Secrets never reach the logs.** Values under sensitive keys (`authorization`, `password`,
  `token`, `api_key`, ... plus `redact_keys`) are masked, and the configured credential is masked
  wherever it appears, including inside free text.
- **Bounded cost per call.** Request and response sizes are capped (the response is streamed
  and cut off at the limit) and each attempt has a timeout.
- **Retries are conservative.** `429` is retried for any method. `5xx` and dropped connections
  are retried only for idempotent methods (`GET`, `PUT`, `DELETE`, ...), so a `POST` that timed
  out is not sent twice. A failed connect is retried for any method because nothing was sent.
  Backoff is exponential with full jitter; `Retry-After` is honoured, capped at
  `backoff_max_seconds`.

The bridge does not make an unsafe API safe. It narrows what an agent can reach to the operations
you list, with the permissions of the credential you give it. Use a scoped, least-privilege key.

## Logs

One JSON object per line on stderr (stdout is the MCP transport):

```json
{"ts":"2026-12-04T23:10:07.371Z","level":"info","event":"tool_call","tool":"findPetsByStatus","method":"GET","path":"/pet/findByStatus","args":{"status":"available"},"outcome":"ok","status":200,"attempts":1,"response_bytes":17417,"duration_ms":1097}
{"ts":"2026-12-04T23:10:07.376Z","level":"warning","event":"tool_call_blocked","tool":"deleteUser"}
```

Events: `server_start`, `tool_call` (outcome `ok`, `http_error` or `error`), `tool_call_rejected`
(failed validation), `tool_call_blocked` (not allowlisted), `tool_skipped` (dropped by read-only
mode), `server_stop`.

## Limitations

- OpenAPI 3.0 and 3.1 only (no Swagger 2.0). Local `$ref`s only; split specs need bundling first,
  e.g. with `redocly bundle`.
- Request bodies must be JSON. Operations with only form or multipart bodies (file uploads) can't
  be allowlisted. Cookie parameters are ignored.
- Query arrays are sent in the default `form, explode=true` style (`?tags=a&tags=b`). Other
  `style` settings are not implemented.
- Recursive schemas are cut off at the first repeat in the tool's argument schema; the upstream
  API still does its own validation.
- Static credentials only (bearer token or API key header). No OAuth flows and no per-user auth.
- stdio transport only.

## Development

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests run the HTTP client against a real local HTTP server with scripted replies, so
timeouts, streaming limits and retries are exercised over a socket, and run the MCP server through
the SDK's in-process client.

## License

MIT
