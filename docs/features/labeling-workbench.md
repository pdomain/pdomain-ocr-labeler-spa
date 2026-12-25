---
kind: feature
status: active
owner: maintainers
created: 2026-12-25
last_verified: 2026-12-25
---

# Labeling workbench

## Sub-features

- `feat.workbench-load` (`human`, `ui`) — Serve the bundled React SPA and load a project/page.
- `feat.workbench-review` (`human`, `ui`) — Edit word text, region roles, glyph annotations, and
  typography marks, then save.

## How to get to it

- Web UI: launch `just run` (or `uv run pdomain-ocr-labeler-ui`) and open `http://127.0.0.1:<port>/`.
- Programmatic continuation: `pdomain-ocr-labeler-control` and `pdomain-ocr-labeler-mcp` operate on the same project state.

## Driving it

```sh manual feat.workbench-load requires headless chromium via just e2e-browser
AI=1 just e2e-browser
```

```text judgment feat.workbench-review interactive visual review of canvas overlays and panel layout
Inspect a loaded page in the workbench, edit a word and glyph mark, save, reload, and confirm persistence.
```

## Gotchas

- `src/pdomain_ocr_labeler_spa/static/index.html` must be built via `just frontend-build` before serving the bundled SPA.
- Playwright browser tests require `just setup-e2e` (Chromium) once per machine.
