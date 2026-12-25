"""Expose the labeler HTTP workflow over MCP stdio."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import JsonValue, TypeAdapter, ValidationError

from .control_cli import DEFAULT_BASE_URL, WORKFLOW_ROUTES, ControlClient, ControlError, ImageResult, Options

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_CROP_OPTIONS = (
    "line_index",
    "word_index",
    "word_id",
    "region_id",
    "bbox",
    "padding",
    "width",
    "image_format",
)
_BODY_OPTIONAL = frozenset({"ocr-all", "save-all", "propose-page-kinds", "propose", "autolabel-apply"})
_BODY_ROUTES = {
    "export": ("post", "/api/projects/{project_id}/export"),
    "propose": ("post", "/api/projects/{project_id}/regions/propose"),
    "region-edit": ("patch", "/api/projects/{project_id}/pages/{page_index}/regions/{region_id}"),
    "region-review": (
        "post",
        "/api/projects/{project_id}/pages/{page_index}/regions/proposals/{proposal_id}/accept",
    ),
}
_SCHEMA_PREFIX = "#/components/schemas/"


def _member(value: JsonValue, key: str) -> JsonValue:
    return value.get(key) if isinstance(value, dict) else None


def _bind_schema_refs(
    schema: JsonValue,
    components: dict[str, JsonValue],
    definitions: dict[str, JsonValue],
) -> JsonValue:
    if isinstance(schema, list):
        return [_bind_schema_refs(item, components, definitions) for item in schema]
    if not isinstance(schema, dict):
        return schema
    expanded = {key: _bind_schema_refs(value, components, definitions) for key, value in schema.items()}
    ref = expanded.get("$ref")
    if isinstance(ref, str) and ref.startswith(_SCHEMA_PREFIX):
        name = ref.removeprefix(_SCHEMA_PREFIX)
        if name not in definitions and name in components:
            definitions[name] = None
            definitions[name] = _bind_schema_refs(components[name], components, definitions)
        expanded["$ref"] = f"#/$defs/{name}"
    return expanded


def _body_schema(command: str, openapi: JsonValue, definitions: dict[str, JsonValue]) -> JsonValue:
    route = WORKFLOW_ROUTES.get(command)
    fallback: dict[str, JsonValue] = {
        "type": "object",
        "description": "Request body from the labeler's /openapi.json.",
    }
    mapping = (route.method.lower(), route.path) if route is not None else _BODY_ROUTES.get(command)
    if mapping is None:
        return fallback
    method, path = mapping
    operation = _member(_member(_member(openapi, "paths"), path), method)
    content = _member(_member(operation, "requestBody"), "content")
    schema = _member(_member(content, "application/json"), "schema")
    components = _member(_member(openapi, "components"), "schemas")
    if not isinstance(schema, dict):
        return fallback
    return _bind_schema_refs(schema, components if isinstance(components, dict) else {}, definitions)


@dataclass(frozen=True)
class ToolSpec:
    command: str
    description: str
    positional: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    required: tuple[str, ...] = ()

    def definition(self, options_schema: Mapping[str, object], openapi: JsonValue) -> types.Tool:
        properties: dict[str, object] = {
            name: {"type": "integer", "minimum": 0}
            if name.endswith("_index")
            else {"type": "string", "minLength": 1}
            for name in self.positional
        }
        if self.command == "region-review":
            properties["action"] = {"enum": ["accept", "reject", "unreject"]}
        definitions: dict[str, JsonValue] = {}
        for name in (*self.optional, *self.required):
            if name == "body":
                properties[name] = _body_schema(self.command, openapi, definitions)
            elif name == "word_id":
                properties[name] = {"type": "string", "minLength": 1}
            else:
                properties[name] = options_schema[name]
        return types.Tool(
            name=self.command.replace("-", "_"),
            description=self.description,
            inputSchema={
                "type": "object",
                "properties": properties,
                "required": [*self.positional, *self.required],
                "additionalProperties": False,
                **({"$defs": definitions} if definitions else {}),
            },
            annotations=types.ToolAnnotations(readOnlyHint=self.command in _READ_ONLY),
        )

    def options(self, arguments: dict[str, object], *, actor: str) -> Options:
        values = {key: arguments[key] for key in (*self.optional, *self.required) if key in arguments}
        if "word_id" in values:
            values["word_id"] = [values["word_id"]]
        return Options.model_validate(
            {
                **values,
                "command": self.command,
                "arguments": [str(arguments[key]) for key in self.positional],
                "actor": actor,
                "provenance_tier": "llm_silver",
            }
        )


_LEGACY_TOOLS = (
    ToolSpec("state", "Read current labeler automation state."),
    ToolSpec("catalog", "List PGDP books.", optional=("query", "limit", "offset")),
    ToolSpec("catalog-pages", "List source pages in a PGDP book.", ("project_id",), ("limit", "offset")),
    ToolSpec(
        "prepare",
        "Prepare selected pages or a whole PGDP book.",
        ("project_id",),
        ("all_pages", "page"),
        ("request_id",),
    ),
    ToolSpec(
        "load",
        "Load a prepared book or local image project by server-side path.",
        ("project_root",),
        ("page_index",),
    ),
    ToolSpec("page", "Read a page's current text, geometry and review status.", ("project_id", "page_index")),
    ToolSpec(
        "ocr",
        "Queue OCR for one page.",
        ("project_id", "page_index"),
        ("engine", "force", "use_edited_image"),
    ),
    ToolSpec(
        "align",
        "Align a page against its PGDP source text.",
        ("project_id", "page_index"),
        required=("request_id", "generation"),
    ),
    ToolSpec("inspect", "Read a page's current source alignment.", ("project_id", "page_index")),
    ToolSpec("propose", "Queue region proposals.", ("project_id",), ("body",)),
    ToolSpec("proposals", "Read a page's region proposals.", ("project_id", "page_index")),
    ToolSpec(
        "region-review",
        "Accept, reject or unreject a region proposal.",
        ("project_id", "page_index", "proposal_id", "action"),
        ("body",),
    ),
    ToolSpec(
        "region-edit",
        "Edit a confirmed region.",
        ("project_id", "page_index", "region_id"),
        required=("body",),
    ),
    ToolSpec(
        "export", "Queue a train-split DocTR export.", ("project_id",), ("page_index", "regions_only", "body")
    ),
    ToolSpec("job", "Read a job's current status and result.", ("job_id",)),
    ToolSpec("cancel", "Request cancellation of an active job.", ("job_id",)),
)
_READ_ONLY = frozenset(
    {"state", "catalog", "catalog-pages", "inspect", "proposals", "job"}
    | {command for command, route in WORKFLOW_ROUTES.items() if route.method == "GET"}
)


def _tool_specs() -> dict[str, ToolSpec]:
    specs = {spec.command.replace("-", "_"): spec for spec in _LEGACY_TOOLS}
    for command, route in WORKFLOW_ROUTES.items():
        optional: tuple[str, ...] = ()
        required: tuple[str, ...] = ()
        if command == "crop":
            optional = _CROP_OPTIONS
        elif command == "image":
            optional = ("width",)
        elif command == "autolabel-proposals":
            optional = ("page_idx", "run_id", "status")
        elif command == "autolabel-disagreements":
            optional = ("page_idx", "run_id")
        elif route.method == "POST":
            if command in _BODY_OPTIONAL:
                optional = ("body",) if command != "save-all" else ()
            else:
                required = ("body",)
        specs[command.replace("-", "_")] = ToolSpec(
            command, route.description, route.parameters(), optional, required
        )
    return specs


def _json_result(value: JsonValue, *, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structuredContent=value if isinstance(value, dict) else None,
        isError=is_error,
    )


def _call_tool(base_url: str, options: Options) -> types.CallToolResult:
    if options.command == "export" and (options.body or {}).get("dataset_split", "train") != "train":
        raise ControlError("MCP exports use the train split", error="invalid_arguments")
    with httpx.Client(base_url=base_url, timeout=options.timeout) as http:
        response = ControlClient(http).execute(options)
    if isinstance(response, ImageResult):
        return types.CallToolResult(
            content=[
                types.ImageContent(
                    type="image",
                    data=base64.b64encode(response.content).decode("ascii"),
                    mimeType=response.mime_type,
                )
            ],
            structuredContent={"crop_box": response.crop_box, "image_size": response.image_size},
        )
    return _json_result(response)


def _read_openapi(base_url: str) -> JsonValue:
    try:
        with httpx.Client(base_url=base_url, timeout=2) as http:
            return ControlClient(http).request("GET", "/openapi.json")
    except ControlError:
        return None


def build_server(*, base_url: str, actor: str) -> Server[dict[str, object]]:
    server = Server[dict[str, object]]("pdomain-ocr-labeler")
    specs = _tool_specs()
    properties = TypeAdapter(dict[str, object]).validate_python(Options.model_json_schema()["properties"])

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        openapi = await anyio.to_thread.run_sync(_read_openapi, base_url)
        return [spec.definition(properties, openapi) for spec in specs.values()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, object]) -> types.CallToolResult:
        spec = specs.get(name)
        if spec is None:
            error = ControlError(f"unknown tool {name!r}", error="invalid_arguments")
            return _json_result(error.envelope(), is_error=True)
        try:
            options = spec.options(arguments, actor=actor)
            return await anyio.to_thread.run_sync(_call_tool, base_url, options)
        except ControlError as exc:
            return _json_result(exc.envelope(), is_error=True)
        except (ValidationError, ValueError) as exc:
            return _json_result(ControlError(str(exc), error="invalid_arguments").envelope(), is_error=True)

    return server


async def _serve(*, base_url: str, actor: str) -> None:
    server = build_server(base_url=base_url, actor=actor)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pdomain-ocr-labeler-mcp")
    _ = parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Running labeler HTTP origin")
    _ = parser.add_argument(
        "--actor", default="subscription-agent", help="Actor recorded on silver review writes"
    )
    args: dict[str, object] = vars(parser.parse_args(argv))
    base_url = str(args["base_url"]).rstrip("/")
    actor = str(args["actor"])

    async def run() -> None:
        await _serve(base_url=base_url, actor=actor)

    anyio.run(run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
