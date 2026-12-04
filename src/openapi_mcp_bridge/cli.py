"""Command line entry point.

openapi-mcp-bridge serve --spec ./openapi.yaml --config bridge.yaml
openapi-mcp-bridge tools --spec ./openapi.yaml --config bridge.yaml
openapi-mcp-bridge operations --spec ./openapi.yaml
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import anyio

from . import __version__
from .config import BridgeConfig, ConfigError, load_config
from .jsonlog import configure_logging, log_event
from .redact import Redactor
from .server import Bridge
from .spec import SpecError, load_spec
from .tools import AllowlistError


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, SpecError, AllowlistError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openapi-mcp-bridge",
        description="Expose an allowlisted subset of an OpenAPI 3 API as an MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(required=True, metavar="command")

    serve = sub.add_parser("serve", help="run the MCP server over stdio")
    _add_common(serve)
    serve.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING"])
    serve.set_defaults(func=_cmd_serve)

    tools = sub.add_parser("tools", help="print the tools the config would expose, then exit")
    _add_common(tools)
    tools.set_defaults(func=_cmd_tools)

    ops = sub.add_parser("operations", help="list every operation in the spec")
    ops.add_argument("--spec", required=True, help="path to the OpenAPI 3 spec (YAML or JSON)")
    ops.set_defaults(func=_cmd_operations)
    return parser


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--spec", required=True, help="path to the OpenAPI 3 spec (YAML or JSON)")
    p.add_argument("--config", required=True, help="path to the bridge YAML config")
    p.add_argument(
        "--read-only",
        action="store_true",
        default=None,
        help="expose GET operations only, regardless of the config file",
    )
    p.add_argument("--base-url", help="override the upstream base URL")


def _load_config(args: argparse.Namespace) -> BridgeConfig:
    return load_config(args.config).with_overrides(read_only=args.read_only, base_url=args.base_url)


def _cmd_serve(args: argparse.Namespace) -> int:
    config = _load_config(args)
    # Logging is configured before anything else so the secret is masked from the first line.
    secret = config.auth.secret()
    configure_logging(
        Redactor(extra_keys=config.redact_keys, secrets=[secret] if secret else []),
        level=args.log_level,
    )
    bridge = Bridge(load_spec(args.spec), config)
    log_event(
        "server_start",
        server=config.server_name,
        upstream=bridge.upstream.base_url,
        read_only=config.read_only,
        auth=config.auth.type,
        tools=sorted(bridge.tools),
    )
    anyio.run(_serve, bridge)
    return 0


async def _serve(bridge: Bridge) -> None:
    from mcp.server.stdio import stdio_server

    server = bridge.build_server()
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await bridge.upstream.aclose()
        log_event("server_stop")


def _cmd_tools(args: argparse.Namespace) -> int:
    config = _load_config(args)
    bridge = Bridge(load_spec(args.spec), config)
    print(f"upstream: {bridge.upstream.base_url}")
    print(f"read_only: {str(config.read_only).lower()}")
    print(f"tools ({len(bridge.tools)}):")
    for name, tool in bridge.tools.items():
        print(f"  {name:<28} {tool.operation.key}")
    return 0


def _cmd_operations(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    for op in spec.operations:
        note = f"  (unsupported: {op.unsupported_reason})" if op.unsupported_reason else ""
        print(f"{op.operation_id or '-':<28} {op.key}{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
