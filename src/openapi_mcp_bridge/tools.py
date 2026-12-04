"""Turn the allowlist into the concrete set of tools the server will expose."""

from __future__ import annotations

from dataclasses import dataclass, replace

from .spec import ApiSpec, Operation, build_input_schema

# Header parameters with these names are never exposed as tool arguments. The
# transport owns them, and letting a caller set them could override credentials.
RESERVED_HEADERS = frozenset(
    {
        "accept",
        "authorization",
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "host",
        "proxy-authorization",
        "transfer-encoding",
    }
)

_MAX_DESCRIPTION = 1024


class AllowlistError(ValueError):
    pass


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    operation: Operation


@dataclass(frozen=True)
class Selection:
    tools: tuple[ToolDef, ...]
    skipped_read_only: tuple[str, ...]  # allowlisted but dropped by read-only mode


def select_tools(
    spec: ApiSpec,
    allow: tuple[str, ...] | list[str],
    *,
    read_only: bool = False,
    auth_header: str | None = None,
) -> Selection:
    """Resolve allowlist entries to operations. Anything not listed is not exposed.

    Fails loudly on entries that match nothing, so a renamed operationId upstream
    does not silently shrink (or, with a fallback, widen) what is exposed.
    """
    if not allow:
        raise AllowlistError(
            "allowlist is empty, so no tools would be exposed; "
            "add operationIds or 'METHOD /path' entries under `allow`"
        )

    blocked_headers = set(RESERVED_HEADERS)
    if auth_header:
        blocked_headers.add(auth_header.lower())

    tools: dict[str, ToolDef] = {}
    skipped: list[str] = []
    unknown: list[str] = []
    for selector in allow:
        op = spec.find(selector)
        if op is None:
            unknown.append(selector)
            continue
        if op.unsupported_reason:
            raise AllowlistError(f"{selector}: cannot be exposed ({op.unsupported_reason})")
        if read_only and not op.is_read_only:
            skipped.append(selector)
            continue
        op = _strip_blocked_headers(op, blocked_headers)
        tools[op.tool_name] = ToolDef(op.tool_name, describe(op), op)

    if unknown:
        raise AllowlistError(
            "allowlist entries match no operation in the spec: " + ", ".join(unknown)
        )
    return Selection(tuple(tools.values()), tuple(skipped))


def describe(op: Operation) -> str:
    parts = [p for p in (op.summary, op.description) if p]
    if len(parts) == 2 and parts[1].startswith(parts[0].rstrip(".")):
        parts = parts[1:]
    text = "\n\n".join(parts) or op.key
    if len(text) > _MAX_DESCRIPTION:
        text = text[: _MAX_DESCRIPTION - 3] + "..."
    suffix = f"\n\n[{op.key}]" + (" (deprecated)" if op.deprecated else "")
    return text + suffix


def _strip_blocked_headers(op: Operation, blocked: set[str]) -> Operation:
    kept = [p for p in op.parameters if not (p.location == "header" and p.name.lower() in blocked)]
    if len(kept) == len(op.parameters):
        return op
    return replace(
        op,
        parameters=tuple(kept),
        input_schema=build_input_schema(kept, op.body_schema, op.body_required),
    )
