---
kind: plan
status: active
owner: maintainers
created: 2026-12-16
last_verified: 2026-12-16
---

# LLM-driven OCR book labeling plan

This plan closes the seven gaps that block an automated language model from pulling a book, labeling its pages, and exporting a training-ready DocTR dataset. Work is split into seven requirements (`REQ-1` through `REQ-7`). Owner policy decisions (`b-20261216-0405-20d4` and `b-20261216-0407-3e5d`) are resolved, and `REQ-1`, `REQ-2`, `REQ-3`, and `REQ-5` are complete.

## Agent Index

- **Kind:** plan
- **Status:** active
- **Owner:** maintainers
- **Last verified:** 2026-12-16
- **Read when:** planning or implementing LLM-driven OCR book labeling, batch labeling endpoints, crop retrieval, provenance separation, MCP or CLI automation, or end-to-end labeling verification.
- **Search terms:** LLM book labeling, REQ-1, REQ-2, REQ-3, REQ-4, REQ-5, REQ-6, REQ-7, crop API, gt-batch, typography corrections-batch, ocr-all, provenance tier, MCP server.

## Goal

Enable an automated workflow that prepares a book, runs OCR across all pages, and inspects visual crops. It must submit batch ground-truth, full nine-label inline typography, and glyph labels, then export DocTR datasets as train-only `llm_silver` data without contaminating human-gold evaluation splits.

Today's FastAPI service exposes more than ninety typed routes, a control CLI (`pdomain-ocr-labeler-control`), and an offline DocTR exporter (`pdomain-ocr-labeler-spa-export`). Automated labeling originally failed on six concrete gaps (gaps 1, 2, 3, 4, and 6 are now closed by `REQ-1`, `REQ-2`, `REQ-3`, and `REQ-5`):

1. **Closed (`REQ-1`):** Prepared PGDP books (`book-labeling-manifest.json`) previously failed DocTR export with HTTP 422 in `src/pdomain_ocr_labeler_spa/api/export.py` and `src/pdomain_ocr_labeler_spa/core/jobs/handlers/export.py`. Export now freezes verified sealed page leases into `BlobStore` under full nine-label typography gating.
2. **Closed (`REQ-3`):** No image crop endpoint existed. `GET .../pages/{idx}/crop` now serves word, line, region, and bounding-box crops with clamped padding and width scaling.
3. **Closed (`REQ-3`, `REQ-5`):** Per-word round trips previously multiplied API overhead, and `export_cli.py` skipped the typography gate enforced by `api/export.py`. Batch ground-truth (`words/gt-batch`), batch typography (`typography/corrections-batch`), and book-wide OCR (`ocr-all`) are shipped, and `export_cli.py` now enforces full parity with `api/export.py` gates.
4. **Closed (`REQ-2`):** Review writes now record `actor` and `provenance_tier` (`human_gold`, `llm_silver`, `mixed`). `llm_silver` and `mixed` export only to `train`. Human-gold validation and test pages refuse non-gold writes, and those fields are kept on `doctr-export/manifest.json` across later rewrites (see [Repository boundaries](../architecture/30-repository-boundaries.md)).
5. **Open (`REQ-4`):** The control CLI omits review-queue, page-kind, word ground-truth, validation, typography, glyph, image/crop, and save-all commands. No MCP server exists yet.
6. **Closed (`REQ-5`, SPA side):** Prepared PGDP requests previously capped `page_keys` at 100 per call in `src/pdomain_ocr_labeler_spa/api/pgdp.py`. `POST /api/pgdp/prepare` now accepts up to 10,000 `page_keys` per request plus `all_pages=true` catalog pagination.

## Architecture

The labeler SPA remains the single domain owner for page state, journals, and dataset export. External clients — the expanded control CLI, a thin stdio MCP server, and the subscription-driven agent skill/workflow — call the typed FastAPI HTTP API. They never duplicate domain logic or read internal store files directly.

```
Book source (PGDP / local images)
        │
        ▼
FastAPI HTTP API (pdomain-ocr-labeler-spa)
  ├── Book jobs: POST .../ocr-all, propose-page-kinds, propose-regions, export
  ├── Visual inspection: GET .../pages/{idx}/crop (word / line / region / bbox + padding)
  ├── Batch writes: POST .../words/gt-batch, POST .../typography/corrections-batch
  └── Provenance: actor + provenance_tier (human_gold / llm_silver / mixed) on writes and DoctrExportManifest
        ▲
        │ HTTP + OpenAPI contract
Thin clients (no duplicated domain logic)
  ├── pdomain-ocr-labeler-control (CLI)
  ├── pdomain-ocr-labeler-mcp (stdio MCP wrapper)
  └── Subscription-driven agent skill / workflow (zero direct API spend)
```

## Tech Stack

- **Backend:** Python 3.13, FastAPI, Pydantic v2, asyncio `JobRunner`, Pillow (`PIL`), `pdomain-book-tools`, `pdomain-book-contracts`, `pdomain-ops`, and `pdomain-pgdp-measure`.
- **Persistence:** Append-only event/blob `LabelerPageStore`, content-addressed `BlobStore`, append-only JSONL typography correction journal (`TypographyCorrectionLog`), and sealed `memfd` page leases on Linux for prepared books.
- **Contract sync:** OpenAPI schema exported to `frontend/src/api/types.ts` via `just openapi-export`.
- **Verification:** `pytest` (unit + integration), `basedpyright` (recommended mode), `ruff`, frontend `tsc`/`eslint`/`vitest`/`knip`, `agent-practice-docs check --strict`, and `agent-practice-sprawl --strict` via `just ci`.

## Global Constraints

- **No duplicated domain logic:** CLI and MCP wrappers must call the FastAPI HTTP API. They must never bypass locks, page stores, or typography journals.
- **No contamination of human-gold splits (`b-20261216-0405-20d4`):** LLM-produced labels use train-only `llm_silver` provenance across review writes and `DoctrExportManifest`, keeping human-gold validation and test sets isolated.
- **Full nine-label typography and glyph review (`b-20261216-0405-20d4`):** First-pass LLM labeling covers full nine-label inline typography and glyph review with no typography export gate bypass.
- **Subscription-driven execution (`b-20261216-0407-3e5d`):** Automated labeling runs through subscription agents driving MCP/CLI with zero direct Anthropic API spend rather than paid API keys.
- **Preserve Linux verified-lease guarantees:** Book-labeling sessions read immutable source pages through verified sealed page leases (`leased_labeling_page` and `bind_page_labeling_lease`) and freeze verified bytes into `BlobStore` before export.
- **Keep sibling boundaries intact:** Shared contract enums and manifest schemas belong in `pdomain-book-contracts` and `pdomain-ops`; source ingestion belongs in `pdomain-source-data`; training loops belong in `pdomain-ocr-training` (see [Repository boundaries](../architecture/30-repository-boundaries.md)).

## Complexity budget

| item | budget | planned | over by | reason |
| --- | --- | --- | --- | --- |
| new modules or packages | 2 | 1 | 0 | Single `ocr_all` job handler module for REQ-3; REQ-1 and REQ-5 extend existing routers and handlers |
| new external services or daemons | 0 | 0 | 0 | Runs in-process inside the existing FastAPI service, asyncio `JobRunner`, and offline CLI |
| new protocols or wire formats | 0 | 0 | 0 | Uses existing JSON/OpenAPI schemas, JPEG/PNG image responses, `BlobStore` snapshots, and v1 typography journal envelopes |
| new abstraction layers or wrappers around a framework | 0 | 0 | 0 | Reuses `LabelerPageStore`, `BlobStore`, `TypographyCorrectionLog`, `leased_labeling_page`, `typography_page_review`, and Pillow directly |
| new lines | 1800 | 1400 | 0 | Bounded implementation and comprehensive pytest coverage for REQ-1, REQ-3, and REQ-5 across existing modules |

## Library search

not needed: REQ-1, REQ-3, and REQ-5 introduce no new third-party dependencies — image cropping reuses Pillow (`PIL.Image`), coordinate conversion reuses `core/regions/coordinates.py`, typography validation reuses `pdomain_book_tools.typography` and `core/typography_review.py`, and frozen export snapshots reuse `pdomain_ops.blob_store.BlobStore`. Future requirements (`REQ-4` MCP transport) will evaluate dependencies before adding any.

## Requirement Backlog (REQ-1 to REQ-7)

| ID | Priority | Owning Repo(s) | Scope | Authorization | Status |
| --- | --- | --- | --- | --- | --- |
| `REQ-1` | P0 | `pdomain-ocr-labeler-spa` | Unblock DocTR export for `book-labeling-manifest.json` via verified sealed page leases frozen into `BlobStore`. | Authorized | Done |
| `REQ-2` | P0 | `pdomain-ocr-labeler-spa`, `pdomain-ops`, `pdomain-book-contracts` | Add `actor` and `provenance_tier` (`human_gold`, `llm_silver`, `mixed`) across review writes and `DoctrExportManifest` for train-only `llm_silver` isolation. | Authorized (`b-20261216-0405-20d4`) | Done |
| `REQ-3` | P0 | `pdomain-ocr-labeler-spa` | Add `GET .../pages/{idx}/crop`, `POST .../words/gt-batch`, `POST .../typography/corrections-batch`, and `POST .../ocr-all` book job. | Authorized | Done |
| `REQ-4` | P1 | `pdomain-ocr-labeler-spa` | Expand `pdomain-ocr-labeler-control` to full workflow coverage and ship a thin `pdomain-ocr-labeler-mcp` stdio server over the HTTP API. | Authorized | Planned |
| `REQ-5` | P1 | `pdomain-ocr-labeler-spa`, `pdomain-source-data` | Lift the 100-page `POST /api/pgdp/prepare` cap for whole books (`page_keys` up to 10,000 + `all_pages=true`) and align `export_cli.py` gates with `api/export.py`. | Authorized | Done |
| `REQ-6` | P1 | `pdomain-ocr-labeler-spa` / agent skill | Build a subscription-driven agent skill and workflow over MCP/CLI (zero paid API spend) covering text, full 9-label inline typography, and glyph review with deterministic pre-filtering and checkpoints. | Authorized (`b-20261216-0407-3e5d`) | Planned |
| `REQ-7` | P1 | `pdomain-ocr-labeler-spa` | Part 1: zero-spend mock-LLM CI end-to-end proof. Part 2: subscription-driven pilot against human-gold pages measuring CER/WER, typography F1, and region IoU. | Authorized (`b-20261216-0407-3e5d`) | Planned |

### REQ-1: Unblock DocTR export for prepared books (Done)

`api/export.py` and `core/jobs/handlers/export.py` now export DocTR detection and recognition datasets from `book-labeling-manifest.json` sessions. For each selected page, `start_export` acquires a verified sealed page lease (`leased_labeling_page`), enforces text validation and full nine-label `typography_page_review` completeness under that lease, verifies `image_sha256` against the bundle pin, and freezes the page content and sealed image bytes into content-addressed `BlobStore` snapshots. `handle_export` rejects book-session jobs that lack frozen snapshots so mutable source paths are never read directly.

### REQ-2: Separate human-gold and LLM-silver provenance (Done)

Review writes record `actor` and `provenance_tier` (`human_gold`, `llm_silver`, `mixed`) in `.pd-pages/label-provenance.jsonl` and on the page provenance node. Word, region, page-kind, glyph, typography, and history writes go through that log. `llm_silver` and `mixed` pages export only to `train`. A validation or test export seals its human-gold pages so a later non-gold write is refused. The shared `DoctrExportManifest` model still ignores unknown fields; the SPA writes `actor`, `provenance_tier`, `train_only`, `dataset_split`, and per-page tiers onto the manifest JSON and copies unknown project fields back after each rewrite. Per `b-20261216-0405-20d4`, LLM-produced labels stay train-only so human-gold evaluation splits refuse non-gold data.

### REQ-3: Visual crop, batch writes, and book-wide OCR (Done)

Eliminate per-word HTTP amplification and add visual crop retrieval:

1. `GET /api/projects/{project_id}/pages/{page_index}/crop` — return a JPEG or PNG crop for a word (`line_index` + `word_index` or `word_id`), line (`line_index`), confirmed region (`region_id`), or pixel bounding box (`bbox=x,y,width,height`) with clamped `padding` and optional `w` width scaling.
2. `POST /api/projects/{project_id}/pages/{page_index}/words/gt-batch` — atomically validate all targets and apply multiple ground-truth text updates (with optional per-item or batch validation) under one page lock, one generation bump, and one store persist.
3. `POST /api/projects/{project_id}/pages/{page_index}/typography/corrections-batch` — atomically append typography corrections for explicit span overrides and optionally mark all remaining active words regular (`mark_remaining_regular=true`) under one page lock, one journal fsync, and one rollup update.
4. `POST /api/projects/{project_id}/ocr-all` — enqueue a cancellable book-wide `ocr_all` job (HTTP 202 `{job_id}`) with optional `force` and `page_indices`, using verified per-page leases on prepared books and isolating per-page failures.

### REQ-4: Full CLI workflow and thin MCP server

Extend `pdomain-ocr-labeler-control` to cover review queues, page kinds, word ground-truth and validation, typography batch review, glyph marks, image crops, and `save-all`. Ship a thin `pdomain-ocr-labeler-mcp` stdio server backed strictly by the HTTP API.

### REQ-5: Whole-book preparation and export gate parity (Done)

- `POST /api/pgdp/prepare` (`src/pdomain_ocr_labeler_spa/api/pgdp.py`) lifts the 100-page cap to 10,000 `page_keys` per request and adds `all_pages=true` so `handle_prepare_pgdp` can paginate `command="pages"` through `SourceDataBridge` and prepare an entire book in one job.
- `src/pdomain_ocr_labeler_spa/core/jobs/handlers/export_cli.py` now enforces full parity with `api/export.py` before writing any output: F-001 safe filter allowlist validation, mutually exclusive mode checks, single-page text-validation enforcement, unindexed validated legacy page rejection, full nine-label `typography_page_review` completeness, and verified sealed page leases frozen into `BlobStore` for `book-labeling-manifest.json` and `labeling-bundle.json` projects while retaining zero module-level FastAPI imports.

### REQ-6: Subscription-driven LLM labeling workflow

Implement a resumable subscription-driven agent skill and workflow driving `pdomain-ocr-labeler-mcp` / `pdomain-ocr-labeler-control` (zero paid API spend, per `b-20261216-0407-3e5d`). The workflow filters high-confidence matches deterministically, inspects visual crops for diffs and ornate typography, submits batch ground-truth, full nine-label inline typography, and glyph marks, and quarantines ambiguous words for human review.

### REQ-7: Automated verification and live pilot

1. **Part 1 (CI, zero spend):** Add an end-to-end pytest suite driving a mock LLM client through `ocr-all`, `crop`, `gt-batch`, `typography/corrections-batch`, glyph review, and DocTR export.
2. **Part 2 (subscription pilot, zero API spend):** Run a 20–50 page pilot against human-gold pages using the subscription-driven workflow to measure CER/WER, typography F1, and region IoU before scaling to full books.

## Owner Policy Decisions (Resolved)

Owner briefs `b-20261216-0405-20d4` and `b-20261216-0407-3e5d` resolved all product-direction policy choices for `h-20261216-0325-8588`:

1. **Silver-data policy (`b-20261216-0405-20d4`):** LLM-produced labels use train-only `llm_silver` provenance, keeping human-gold validation and test sets isolated.
2. **Labeling scope and export gate (`b-20261216-0405-20d4`):** The first pass covers full nine-label inline typography and glyph review — no typography export gate bypass.
3. **Spend and model policy (`b-20261216-0407-3e5d`):** Subscription-driven execution (agent driving MCP/CLI, zero direct Anthropic API spend) rather than paid API keys.
4. **Book source priority (`b-20261216-0407-3e5d`):** All product-direction choices are resolved; the pipeline supports both prepared PGDP books (`book-labeling-manifest.json` with F2/P3 ground truth) and ordinary local image projects.
5. **Orchestrator placement (`b-20261216-0407-3e5d`):** Subscription-driven agent skill/workflow driving the MCP server and CLI rather than a separate paid-API daemon.

## Execution Order

1. **Done:** `REQ-3` (crop, batch GT, batch typography, and `ocr-all` job) with full unit and integration pytest coverage and regenerated OpenAPI types.
2. **Done:** `REQ-1` (sealed-lease DocTR export for prepared books) and `REQ-5` (whole-book preparation cap and `export_cli.py` gate parity).
3. **Done:** `REQ-2` (train-only `llm_silver` provenance across review writes and `DoctrExportManifest`). **Next:** `REQ-4` (full `pdomain-ocr-labeler-control` commands and thin `pdomain-ocr-labeler-mcp` stdio wrapper).
4. **Final:** `REQ-6` (subscription-driven agent skill/workflow) and `REQ-7` (zero-spend mock-LLM CI end-to-end proof and subscription pilot).
