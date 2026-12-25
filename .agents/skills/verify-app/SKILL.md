---
name: verify-app
description: Layer 3 runtime verification for pdomain-ocr-labeler-spa (FastAPI + React SPA, control CLI, and MCP server).
---

# Verify pdomain-ocr-labeler-spa

Layer 3 live verification for the `pdomain-ocr-labeler-spa` web application, HTTP API, control CLI
(`pdomain-ocr-labeler-control`), and MCP server (`pdomain-ocr-labeler-mcp`). Complements `agent-verify`
Stop-hook static checks.

## Launch

Build the SPA bundle and start the server against an isolated scratch data root and ephemeral port:

```bash
SCRATCH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pdomain-labeler-verify.XXXXXX")"
AI=1 just frontend-build
uv run pdomain-ocr-labeler-ui --host 127.0.0.1 --port 0 --data-dir "$SCRATCH_DIR/data"
```

Read the bound port from `.pdlabeler-port` or pass an explicit ephemeral port (e.g., `--port 18080`).
For headless Playwright browser verification, run `AI=1 just e2e-browser` or `AI=1 just e2e`.

## Doctor

Check prerequisites before driving live surfaces:

```bash
uv --version
just --version
agent-practice-docs --version
uv run pdomain-ocr-labeler-ui --version
uv run pdomain-ocr-labeler-control --help >/dev/null
```

## Drive

Execute verification against sub-feature IDs in `docs/features/*.md`:

- Automated deterministic proofs: run the `verify` blocks in `docs/features/*.md` in an isolated scratch
  directory (`SCRATCH_DIR`, `EVIDENCE_DIR`, `TMPDIR`).
- Browser UI flows: run `AI=1 just e2e-browser` or targeted Playwright tests under `tests/e2e/`.
- CLI and API smoke: invoke `uv run pdomain-ocr-labeler-control` and `httpx` / `curl` against
  `http://127.0.0.1:<port>/api/health` and `/openapi.json`.

## Evidence

Write proof logs, transcripts, and screenshots to `$SCRATCH_DIR/evidence/` (or `playwright-report/` for E2E runs).

- **Pass:** command exited 0 and observable output (HTTP 200, JSON payload, CLI exit 0, or Playwright
  assertions) matched the feature doc.
- **Fail:** non-zero exit, unexpected HTTP status, missing UI element, or assertion failure.
- **Unrun (`<reason>`):** prerequisite missing (e.g., Chromium not installed) or step marked `manual` / `judgment`.

## Live install

Inapplicable for local development checkouts (the SPA is run via `just run` or `uv tool install .` on
demand rather than as a standing host daemon or Omarchy plugin).

## Cleanup

Stop the background server process (if launched) and remove temporary scratch directories while keeping
any saved evidence summary:

```bash
rm -rf "$SCRATCH_DIR/data"
```

## Helpers

- `just e2e-browser` — runs `tests/e2e/test_browser_verification.py` against a freshly built SPA bundle in headless Chromium.
- `just openapi-export` — verifies FastAPI schema generation and TypeScript type sync.

## Feature-to-Source Map

| Feature doc | Source paths |
| --- | --- |
| `docs/features/labeling-workbench.md` | `frontend/src/**`, `src/pdomain_ocr_labeler_spa/api/**`, `src/pdomain_ocr_labeler_spa/core/**` |
| `docs/features/control-cli.md` | `src/pdomain_ocr_labeler_spa/control_cli.py`, `src/pdomain_ocr_labeler_spa/__main__.py` |
| `docs/features/mcp-and-api.md` | `src/pdomain_ocr_labeler_spa/mcp_server.py`, `src/pdomain_ocr_labeler_spa/bootstrap.py`, `src/pdomain_ocr_labeler_spa/api/**` |
