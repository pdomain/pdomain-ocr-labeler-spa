from __future__ import annotations

import sys
from datetime import timedelta

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client, types
from mcp.shared.memory import create_connected_server_and_client_session

from pdomain_ocr_labeler_spa.mcp_server import build_server


@pytest.mark.asyncio
async def test_stdio_advertises_typed_workflow_tools() -> None:
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "pdomain_ocr_labeler_spa.mcp_server", "--base-url", "http://127.0.0.1:1"],
    )
    async with (
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=10)) as session,
    ):
        initialized = await session.initialize()
        assert initialized.serverInfo.name == "pdomain-ocr-labeler"
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert {
            "prepare",
            "ocr_all",
            "crop",
            "gt_batch",
            "typography_batch",
            "glyph",
            "review_queue",
            "page_kind",
            "validate_batch",
            "save_all",
            "export",
        } <= tools.keys()
        assert tools["crop"].inputSchema["required"] == ["project_id", "page_index"]
        assert tools["gt_batch"].inputSchema["required"] == ["project_id", "page_index", "body"]
        assert "request" not in tools
        invalid = await session.call_tool("crop", {"project_id": "p", "page_index": -1})
        assert invalid.isError


@pytest.mark.asyncio
async def test_mcp_forwards_image_and_silver_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[httpx.Request] = []
    accept_path = "/api/projects/{project_id}/pages/{page_index}/regions/proposals/{proposal_id}/accept"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/openapi.json":
            return httpx.Response(
                200,
                json={
                    "paths": {
                        "/api/projects/{project_id}/pages/{page_index}/words/gt-batch": {
                            "post": {
                                "requestBody": {
                                    "content": {
                                        "application/json": {"schema": {"$ref": "#/components/schemas/Batch"}}
                                    }
                                }
                            }
                        },
                        accept_path: {
                            "post": {
                                "requestBody": {
                                    "content": {
                                        "application/json": {
                                            "schema": {"$ref": "#/components/schemas/Region"}
                                        }
                                    }
                                }
                            }
                        },
                    },
                    "components": {
                        "schemas": {
                            "Batch": {
                                "type": "object",
                                "required": ["edits"],
                                "properties": {"edits": {"type": "array"}},
                            },
                            "Region": {"type": "object", "properties": {"role": {"type": "string"}}},
                        }
                    },
                },
            )
        calls.append(request)
        if request.url.path.endswith("/crop"):
            assert dict(request.url.params) == {"word_id": "id", "format": "png"}
            return httpx.Response(200, content=b"crop", headers={"Content-Type": "image/png"})
        assert request.url.path == "/api/projects/p/pages/0/words/gt-batch"
        assert request.headers["X-Label-Actor"] == "test-agent"
        assert request.headers["X-Provenance-Tier"] == "llm_silver"
        assert request.content == b'{"edits":[]}'
        return httpx.Response(409, json={"error": "provenance_isolation", "message": "sealed gold"})

    http_client = httpx.Client

    def connect(*, base_url: str, timeout: float) -> httpx.Client:
        return http_client(base_url=base_url, timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr("pdomain_ocr_labeler_spa.mcp_server.httpx.Client", connect)
    server = build_server(base_url="http://test", actor="test-agent")
    async with create_connected_server_and_client_session(server, timedelta(seconds=10)) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert tools["gt_batch"].inputSchema["properties"]["body"] == {"$ref": "#/$defs/Batch"}
        assert tools["region_review"].inputSchema["properties"]["body"] == {"$ref": "#/$defs/Region"}
        target: dict[str, str | int] = {"project_id": "p", "page_index": 0}
        crop = await session.call_tool("crop", {**target, "word_id": "id", "image_format": "png"})
        assert not crop.isError
        image = crop.content[0]
        assert isinstance(image, types.ImageContent)
        assert image.mimeType == "image/png" and image.data == "Y3JvcA=="
        rejected = await session.call_tool("gt_batch", {**target, "body": {"edits": []}})
        assert rejected.isError
        assert rejected.structuredContent is not None
        assert rejected.structuredContent["error"] == "provenance_isolation"
        eval_export = await session.call_tool(
            "export", {"project_id": "p", "body": {"dataset_split": "test"}}
        )
        assert eval_export.isError
        forged = await session.call_tool("gt_batch", {**target, "body": {}, "provenance_tier": "human_gold"})
        assert forged.isError
        missing_edits = await session.call_tool("gt_batch", {**target, "body": {}})
        assert missing_edits.isError
    assert len(calls) == 2
