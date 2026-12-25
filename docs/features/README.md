---
kind: process
status: active
owner: maintainers
created: 2026-12-25
last_verified: 2026-12-25
---

# Features

External capability map for `pdomain-ocr-labeler-spa`, covering human-driven and LLM-driven surfaces.

| Feature | Actors | Surfaces | Summary |
| --- | --- | --- | --- |
| [Labeling workbench](labeling-workbench.md) | `human`, `llm` | `ui`, `api` | Interactive React + Konva OCR review, glyph/typography annotation, rotation, and export. |
| [Control CLI](control-cli.md) | `human`, `llm` | `cli` | `pdomain-ocr-labeler-ui` server launcher and `pdomain-ocr-labeler-control` automation CLI. |
| [MCP and HTTP API](mcp-and-api.md) | `llm`, `human` | `mcp`, `api` | FastAPI OpenAPI surface and `pdomain-ocr-labeler-mcp` server for agent-driven labeling. |

## Coverage

`partial — seeded; unmapped surfaces: export CLI (pdomain-ocr-labeler-spa-export), Docker runtime,`
`and detailed per-panel UI workflows.`
