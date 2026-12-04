"""The MCP server: lists the allowlisted tools and forwards calls upstream."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import jsonschema
from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext

from . import __version__
from .config import BridgeConfig, ConfigError
from .jsonlog import log_event
from .spec import ApiSpec
from .tools import ToolDef, select_tools
from .upstream import IDEMPOTENT_METHODS, UpstreamClient, UpstreamError


def resolve_base_url(spec: ApiSpec, config: BridgeConfig) -> str:
    if config.base_url:
        return config.base_url
    for url in spec.servers:
        if url.startswith(("http://", "https://")):
            return url.rstrip("/")
    hint = f" (the spec only has {spec.servers[0]!r})" if spec.servers else ""
    raise ConfigError(f"no absolute server URL in the spec{hint}; set base_url in the config")


class Bridge:
    def __init__(
        self,
        spec: ApiSpec,
        config: BridgeConfig,
        upstream: UpstreamClient | None = None,
    ) -> None:
        self.spec = spec
        self.config = config
        selection = select_tools(
            spec,
            config.allow,
            read_only=config.read_only,
            auth_header=config.auth.header_name(),
        )
        for selector in selection.skipped_read_only:
            log_event("tool_skipped", logging.WARNING, selector=selector, reason="read_only")
        self.tools: dict[str, ToolDef] = {t.name: t for t in selection.tools}
        # OpenAPI 3.0 schemas are a draft-4 dialect; 3.1 is JSON Schema 2020-12.
        validator_cls = (
            jsonschema.Draft4Validator
            if spec.openapi_version.startswith("3.0")
            else jsonschema.Draft202012Validator
        )
        self._validators = {
            name: validator_cls(t.operation.input_schema) for name, t in self.tools.items()
        }
        self.upstream = upstream or UpstreamClient(
            resolve_base_url(spec, config),
            auth_headers=config.auth.headers(),
            limits=config.limits,
            retries=config.retries,
        )

    def build_server(self) -> Server[Any]:
        return Server(
            self.config.server_name,
            version=__version__,
            instructions=f"Tools for the {self.spec.title or 'upstream'} API.",
            on_list_tools=self.list_tools,
            on_call_tool=self.call_tool,
        )

    def mcp_tools(self) -> list[types.Tool]:
        out = []
        for t in self.tools.values():
            op = t.operation
            out.append(
                types.Tool(
                    name=t.name,
                    description=t.description,
                    input_schema=op.input_schema,
                    annotations=types.ToolAnnotations(
                        read_only_hint=op.is_read_only,
                        destructive_hint=op.method == "DELETE",
                        idempotent_hint=op.method in IDEMPOTENT_METHODS,
                        open_world_hint=True,
                    ),
                )
            )
        return out

    async def list_tools(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self.mcp_tools())

    async def call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        name = params.name
        args = params.arguments or {}
        tool = self.tools.get(name)
        if tool is None:
            # Not allowlisted (or does not exist). Same answer either way.
            log_event("tool_call_blocked", logging.WARNING, tool=name)
            raise MCPError(types.INVALID_PARAMS, f"unknown tool: {name}")

        op = tool.operation
        base = {"tool": name, "method": op.method, "path": op.path, "args": args}

        errors = sorted(self._validators[name].iter_errors(args), key=lambda e: list(e.path))
        if errors:
            messages = [_format_validation_error(e) for e in errors[:5]]
            log_event("tool_call_rejected", logging.WARNING, **base, errors=messages)
            return _error_result("invalid arguments: " + "; ".join(messages))

        started = time.monotonic()
        try:
            resp = await self.upstream.call(op, args)
        except UpstreamError as exc:
            log_event(
                "tool_call",
                logging.WARNING,
                **base,
                outcome="error",
                error=str(exc),
                duration_ms=_ms_since(started),
            )
            return _error_result(str(exc))

        log_event(
            "tool_call",
            logging.INFO if resp.ok else logging.WARNING,
            **base,
            outcome="ok" if resp.ok else "http_error",
            status=resp.status,
            attempts=resp.attempts,
            response_bytes=resp.size_bytes,
            duration_ms=_ms_since(started),
        )
        payload = {"status": resp.status, "body": resp.body}
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
            is_error=not resp.ok,
        )


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


def _format_validation_error(err: jsonschema.ValidationError) -> str:
    where = "/".join(str(p) for p in err.path)
    return f"{where}: {err.message}" if where else err.message


def _ms_since(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
