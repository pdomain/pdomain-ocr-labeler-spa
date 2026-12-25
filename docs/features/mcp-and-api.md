---
kind: feature
status: active
owner: maintainers
created: 2026-12-25
last_verified: 2026-12-25
---

# MCP and HTTP API

## Sub-features

- `feat.api-openapi` (`llm`, `human`, `api`) — Build the FastAPI application and emit a valid OpenAPI JSON schema.
- `feat.mcp-entrypoint` (`llm`, `mcp`) — Expose the `pdomain-ocr-labeler-mcp` console entrypoint for MCP clients.

## How to get to it

- HTTP API: FastAPI app built by `pdomain_ocr_labeler_spa.bootstrap:build_app`, serving `/openapi.json` and `/api/*`.
- MCP server: `uv run pdomain-ocr-labeler-mcp` over stdio.

## Driving it

```sh verify feat.api-openapi
uv run python -c "import json, logging; logging.disable(logging.CRITICAL); from pdomain_ocr_labeler_spa.bootstrap import build_app; schema = build_app().openapi(); assert 'paths' in schema and schema['paths']"
```

```sh manual feat.mcp-entrypoint requires live stdio MCP client handshake
uv run pdomain-ocr-labeler-mcp
```

## Gotchas

- After changing FastAPI request/response models, run `AI=1 just openapi-export` so
  `frontend/src/api/types.ts` stays in sync.
