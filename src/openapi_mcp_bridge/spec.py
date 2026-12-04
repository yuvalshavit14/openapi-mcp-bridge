"""Load an OpenAPI 3 document and turn its operations into tool definitions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")
SUPPORTED_PARAM_LOCATIONS = ("path", "query", "header")

# Tool names must be short and use a restricted character set in most MCP clients.
_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_TOOL_NAME = 64


class SpecError(ValueError):
    """The spec is missing, malformed, or uses something we do not support."""


@dataclass(frozen=True)
class Parameter:
    name: str
    location: str  # "path" | "query" | "header"
    required: bool
    schema: dict[str, Any]
    description: str = ""


@dataclass(frozen=True)
class Operation:
    """One HTTP operation from the spec, flattened and with local $refs resolved."""

    method: str  # upper case
    path: str
    operation_id: str | None
    tool_name: str
    summary: str
    description: str
    parameters: tuple[Parameter, ...] = ()
    body_schema: dict[str, Any] | None = None
    body_required: bool = False
    deprecated: bool = False
    input_schema: dict[str, Any] = field(default_factory=dict)
    # Set when the operation cannot be exposed as a tool; only fatal if allowlisted.
    unsupported_reason: str | None = None

    @property
    def key(self) -> str:
        """`METHOD /path`, the form used in allowlists and logs."""
        return f"{self.method} {self.path}"

    @property
    def is_read_only(self) -> bool:
        return self.method == "GET"


@dataclass(frozen=True)
class ApiSpec:
    title: str
    version: str
    openapi_version: str
    servers: tuple[str, ...]
    operations: tuple[Operation, ...]

    def find(self, selector: str) -> Operation | None:
        """Look up an operation by operationId or by `METHOD /path`."""
        selector = selector.strip()
        method, _, path = selector.partition(" ")
        if path and method.lower() in HTTP_METHODS:
            wanted = f"{method.upper()} {path.strip()}"
            return next((op for op in self.operations if op.key == wanted), None)
        return next((op for op in self.operations if op.operation_id == selector), None)


def load_spec(path: str | Path) -> ApiSpec:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SpecError(f"cannot read spec {path}: {exc}") from exc
    try:
        doc = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise SpecError(f"cannot parse spec {path}: {exc}") from exc
    return parse_spec(doc)


def parse_spec(doc: Any) -> ApiSpec:
    if not isinstance(doc, dict):
        raise SpecError("spec must be a mapping at the top level")
    version = str(doc.get("openapi", ""))
    if not version.startswith("3."):
        raise SpecError(f"only OpenAPI 3.x is supported (got openapi={version or 'missing'!r})")

    resolver = _RefResolver(doc)
    info = doc.get("info") or {}
    servers = tuple(
        str(s["url"]) for s in doc.get("servers") or [] if isinstance(s, dict) and "url" in s
    )

    operations: list[Operation] = []
    seen_names: set[str] = set()
    for path, path_item in (doc.get("paths") or {}).items():
        path_item = resolver.resolve(path_item)
        shared_params = path_item.get("parameters") or []
        for method in HTTP_METHODS:
            raw = path_item.get(method)
            if raw is None:
                continue
            op = _build_operation(resolver, method, path, raw, shared_params)
            if op.tool_name in seen_names:
                raise SpecError(f"duplicate tool name {op.tool_name!r} (from {op.key})")
            seen_names.add(op.tool_name)
            operations.append(op)

    return ApiSpec(
        title=str(info.get("title", "")),
        version=str(info.get("version", "")),
        openapi_version=version,
        servers=servers,
        operations=tuple(operations),
    )


def tool_name_for(operation_id: str | None, method: str, path: str) -> str:
    # Without an operationId: GET /pets/{petId}/photos -> get_pets_petId_photos
    base = operation_id or f"{method.lower()}_{path.strip('/').replace('{', '').replace('}', '')}"
    name = _TOOL_NAME_RE.sub("_", base).strip("_")
    return name[:_MAX_TOOL_NAME] or method.lower()


def _build_operation(
    resolver: _RefResolver,
    method: str,
    path: str,
    raw: dict[str, Any],
    shared_params: list[Any],
) -> Operation:
    # Operation-level parameters override path-level ones with the same (name, in).
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for p in [*shared_params, *(raw.get("parameters") or [])]:
        p = resolver.resolve(p)
        merged[(p["name"], p["in"])] = p

    params = []
    for p in merged.values():
        if p["in"] not in SUPPORTED_PARAM_LOCATIONS:
            continue  # cookie params are not supported
        params.append(
            Parameter(
                name=p["name"],
                location=p["in"],
                required=bool(p.get("required")) or p["in"] == "path",
                schema=resolver.inline(p.get("schema") or {}),
                description=str(p.get("description") or ""),
            )
        )

    body_schema = None
    body_required = False
    if "requestBody" in raw:
        body = resolver.resolve(raw["requestBody"])
        content = body.get("content") or {}
        json_media = next((v for k, v in content.items() if _is_json(k)), None)
        if json_media is not None:
            body_schema = resolver.inline(json_media.get("schema") or {})
            body_required = bool(body.get("required"))

    unsupported_reason = None
    if "requestBody" in raw and body_schema is None:
        unsupported_reason = "request body has no JSON content type"
    arg_names = [p.name for p in params] + (["body"] if body_schema is not None else [])
    clashes = sorted({n for n in arg_names if arg_names.count(n) > 1})
    if clashes:
        unsupported_reason = f"argument name clash: {', '.join(clashes)}"

    operation_id = raw.get("operationId")
    return Operation(
        method=method.upper(),
        path=path,
        operation_id=operation_id,
        tool_name=tool_name_for(operation_id, method, path),
        summary=str(raw.get("summary") or ""),
        description=str(raw.get("description") or ""),
        parameters=tuple(params),
        body_schema=body_schema,
        body_required=body_required,
        deprecated=bool(raw.get("deprecated")),
        input_schema=build_input_schema(params, body_schema, body_required),
        unsupported_reason=unsupported_reason,
    )


def build_input_schema(
    params: list[Parameter],
    body_schema: dict[str, Any] | None,
    body_required: bool,
) -> dict[str, Any]:
    """JSON Schema for the tool's arguments: one property per parameter, plus `body`."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for p in params:
        schema = dict(p.schema)
        if p.description and "description" not in schema:
            schema["description"] = p.description
        properties[p.name] = schema
        if p.required:
            required.append(p.name)
    if body_schema is not None:
        properties["body"] = body_schema
        if body_required:
            required.append("body")
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _is_json(media_type: str) -> bool:
    media_type = media_type.split(";")[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


class _RefResolver:
    """Resolves local `#/...` references. Remote refs are rejected on purpose."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc

    def lookup(self, ref: str) -> Any:
        if not ref.startswith("#/"):
            raise SpecError(f"only local $refs are supported, got {ref!r}")
        node: Any = self._doc
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise SpecError(f"unresolvable $ref {ref!r}")
            node = node[part]
        return node

    def resolve(self, node: Any) -> Any:
        """Follow a top-level $ref chain (for parameters, request bodies, path items)."""
        seen: set[str] = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if ref in seen:
                raise SpecError(f"circular $ref {ref!r}")
            seen.add(ref)
            node = self.lookup(ref)
        return node

    def inline(self, schema: Any, _stack: tuple[str, ...] = ()) -> Any:
        """Return a copy of `schema` with every local $ref inlined.

        Recursive schemas (a Category with child Categories) are cut off at the
        point of recursion and replaced with a permissive `{}`; tool argument
        schemas do not need to be exact all the way down.
        """
        if isinstance(schema, list):
            return [self.inline(item, _stack) for item in schema]
        if not isinstance(schema, dict):
            return schema
        if "$ref" in schema:
            ref = schema["$ref"]
            if ref in _stack:
                return {}
            target = self.inline(self.lookup(ref), (*_stack, ref))
            siblings = {k: v for k, v in schema.items() if k != "$ref"}
            if siblings:
                target = {**target, **self.inline(siblings, _stack)}
            return target
        out: dict[str, Any] = {}
        for key, value in schema.items():
            if key in _OPENAPI_ONLY_KEYWORDS:
                continue
            if key in ("properties", "patternProperties", "$defs") and isinstance(value, dict):
                # Keys here are property names, not keywords: keep them all.
                out[key] = {k: self.inline(v, _stack) for k, v in value.items()}
            else:
                out[key] = self.inline(value, _stack)
        # OpenAPI 3.0 `nullable: true` -> JSON Schema type union.
        if out.pop("nullable", False) is True and isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
        return out


# OpenAPI keywords that are not JSON Schema; dropped so validators do not trip on them.
_OPENAPI_ONLY_KEYWORDS = frozenset({"xml", "example", "discriminator", "externalDocs"})
