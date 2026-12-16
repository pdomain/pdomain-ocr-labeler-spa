---
kind: plan
status: active
owner: maintainers
created: 2026-12-16
last_verified: 2026-12-16
---

# LLM-driven OCR book labeling plan

This plan closes the seven gaps that block an automated language model from pulling a book, labeling its pages, and exporting a training-ready DocTR dataset. Work is split into seven requirements (`REQ-1` through `REQ-7`). Authorized engineering items can start immediately; five policy choices stay blocked on owner approval before live training ingestion or paid model runs begin.

## Agent Index

- **Kind:** plan
- **Status:** active
- **Owner:** maintainers
- **Last verified:** 2026-12-16
- **Read when:** planning or implementing LLM-driven OCR book labeling, batch labeling endpoints, crop retrieval, provenance separation, MCP or CLI automation, or end-to-end labeling verification.
- **Search terms:** LLM book labeling, REQ-1, REQ-2, REQ-3, REQ-4, REQ-5, REQ-6, REQ-7, crop API, gt-batch, typography corrections-batch, ocr-all, provenance tier, MCP server.

## Goal

Enable an automated workflow that prepares a book, runs OCR across all pages, and inspects visual crops. It must submit batch ground-truth and typography labels, then export DocTR datasets without contaminating human-gold evaluation splits.

Today's FastAPI service exposes more than ninety typed routes, a control CLI (`pdomain-ocr-labeler-control`), and an offline DocTR exporter (`pdomain-ocr-labeler-spa-export`). However, end-to-end automated labeling fails on six concrete gaps:

1. Prepared PGDP books (`book-labeling-manifest.json`) cannot export DocTR datasets. Both `src/pdomain_ocr_labeler_spa/api/export.py` (line 245) and `src/pdomain_ocr_labeler_spa/core/jobs/handlers/export.py` (line 1067) reject `has_book_labeling_session` with HTTP 422.
2. No image crop endpoint exists. `GET .../pages/{idx}/image` serves only full-page JPEGs, leaving vision models without word, line, region, or bounding-box crops.
3. Per-word round trips multiply API overhead. General export requires complete nine-label typography review (`src/pdomain_ocr_labeler_spa/api/export.py`, lines 297–305), yet typography only accepts per-word reads and writes (600+ requests per page). There is no batch ground-truth edit route, no batch typography route, and no book-wide OCR job. In addition, `export_cli.py` skips the typography gate that `api/export.py` enforces.
4. No provenance tier separates human labels from model labels across word edits, regions, page kinds, glyph annotations, or `doctr-export/manifest.json`. Mixing both risks leaking model labels into human-gold validation and test splits (see [Repository boundaries](../architecture/30-repository-boundaries.md)).
5. The control CLI omits review-queue, page-kind, word ground-truth, validation, typography, glyph, image/crop, and save-all commands. No MCP server exists.
6. Prepared PGDP requests cap `page_keys` at 100 per call (`src/pdomain_ocr_labeler_spa/api/pgdp.py`, line 22), and `PATCH .../source-alignment/groups/{id}` stores alignment annotations without applying ground-truth text to words.

## Architecture

The labeler SPA remains the single domain owner for page state, journals, and dataset export. External clients — the expanded control CLI, a thin stdio MCP server, and any LLM orchestrator — call the typed FastAPI HTTP API. They never duplicate domain logic or read internal store files directly.

```
Book source (PGDP / local images)
        │
        ▼
FastAPI HTTP API (pdomain-ocr-labeler-spa)
  ├── Book jobs: POST .../ocr-all, propose-page-kinds, propose-regions, export
  ├── Visual inspection: GET .../pages/{idx}/crop (word / line / region / bbox + padding)
  ├── Batch writes: POST .../words/gt-batch, POST .../typography/corrections-batch
  └── Provenance: actor + provenance_tier on writes and DoctrExportManifest
        ▲
        │ HTTP + OpenAPI contract
Thin clients (no duplicated domain logic)
  ├── pdomain-ocr-labeler-control (CLI)
  ├── pdomain-ocr-labeler-mcp (stdio MCP wrapper)
  └── Tiered LLM orchestrator (pre-filter -> Haiku -> Sonnet -> quarantine)
```

## Tech Stack

- **Backend:** Python 3.13, FastAPI, Pydantic v2, asyncio `JobRunner`, Pillow (`PIL`), `pdomain-book-tools`, `pdomain-book-contracts`, `pdomain-ops`, and `pdomain-pgdp-measure`.
- **Persistence:** Append-only event/blob `LabelerPageStore`, content-addressed `BlobStore`, append-only JSONL typography correction journal (`TypographyCorrectionLog`), and sealed `memfd` page leases on Linux for prepared books.
- **Contract sync:** OpenAPI schema exported to `frontend/src/api/types.ts` via `just openapi-export`.
- **Verification:** `pytest` (unit + integration), `basedpyright` (recommended mode), `ruff`, frontend `tsc`/`eslint`/`vitest`/`knip`, `agent-practice-docs check --strict`, and `agent-practice-sprawl --strict` via `just ci`.

## Global Constraints

- **No duplicated domain logic:** CLI and MCP wrappers must call the FastAPI HTTP API. They must never bypass locks, page stores, or typography journals.
- **No contamination of human-gold splits:** Model-authored labels must carry explicit machine provenance (`llm_silver` or `mixed`) before any automated dataset enters training or evaluation pipelines.
- **Preserve Linux verified-lease guarantees:** Book-labeling sessions read immutable source pages through verified sealed page leases (`leased_labeling_page` and `bind_page_labeling_lease`).
- **Keep sibling boundaries intact:** Shared contract enums and manifest schemas belong in `pdomain-book-contracts` and `pdomain-ops`; source ingestion belongs in `pdomain-source-data`; training loops belong in `pdomain-ocr-training` (see [Repository boundaries](../architecture/30-repository-boundaries.md)).
- **Respect owner policy gates:** Do not enable live paid LLM spend or push model labels into training pipelines until the owner settles the five open policy decisions below.

## Complexity budget

| item | budget | planned | over by | reason |
| --- | --- | --- | --- | --- |
| new modules or packages | 2 | 1 | 0 | Single `ocr_all` job handler module for REQ-3; other routes extend existing routers |
| new external services or daemons | 0 | 0 | 0 | Runs in-process inside the existing FastAPI service and asyncio `JobRunner` |
| new protocols or wire formats | 0 | 0 | 0 | Uses existing JSON/OpenAPI schemas, JPEG/PNG image responses, and v1 typography journal envelopes |
| new abstraction layers or wrappers around a framework | 0 | 0 | 0 | Reuses `LabelerPageStore`, `TypographyCorrectionLog`, `leased_labeling_page`, and Pillow directly |
| new lines | 1500 | 900 | 0 | Bounded implementation and comprehensive pytest coverage for REQ-3 across existing modules |

## Library search

not needed: REQ-3 introduces no new third-party dependencies — image cropping reuses Pillow (`PIL.Image`), coordinate conversion reuses `core/regions/coordinates.py`, and typography validation reuses `pdomain_book_tools.typography` and `core/typography_review.py`. Future requirements (`REQ-4` MCP transport and `REQ-6` LLM client) will perform dedicated library evaluation before adding dependencies.

## Requirement Backlog (REQ-1 to REQ-7)

| ID | Priority | Owning Repo(s) | Scope | Authorization | Status |
| --- | --- | --- | --- | --- | --- |
| `REQ-1` | P0 | `pdomain-ocr-labeler-spa` | Unblock DocTR export for `book-labeling-manifest.json` via verified sealed page leases frozen into `BlobStore`. | Authorized | Planned |
| `REQ-2` | P0 | `pdomain-ocr-labeler-spa`, `pdomain-ops`, `pdomain-book-contracts` | Add `actor` and `provenance_tier` (`human_gold`, `llm_silver`, `mixed`) across review writes and `DoctrExportManifest`. | Policy-gated (Decision 1) | Planned |
| `REQ-3` | P0 | `pdomain-ocr-labeler-spa` | Add `GET .../pages/{idx}/crop`, `POST .../words/gt-batch`, `POST .../typography/corrections-batch`, and `POST .../ocr-all` book job. | Authorized | Done |
| `REQ-4` | P1 | `pdomain-ocr-labeler-spa` | Expand `pdomain-ocr-labeler-control` to full workflow coverage and ship a thin `pdomain-ocr-labeler-mcp` stdio server over the HTTP API. | Authorized | Planned |
| `REQ-5` | P1 | `pdomain-ocr-labeler-spa`, `pdomain-source-data` | Remove the 100-page `POST /api/pgdp/prepare` cap for whole books and align `export_cli.py` gates with `api/export.py`. | Authorized | Planned |
| `REQ-6` | P1 | Orchestrator (placement TBD) | Build a tiered LLM runner: deterministic pre-filter, Haiku bulk pass, Sonnet escalation, quarantine on low confidence, resumable checkpoints, and USD/token caps. | Policy-gated (Decisions 2, 3, 5) | Planned |
| `REQ-7` | P1 | `pdomain-ocr-labeler-spa` | Part 1: zero-spend mock-LLM CI end-to-end proof. Part 2: 20–50 page live pilot against human-gold pages measuring CER/WER, typography F1, region IoU, and cost per page. | Part 1 authorized; Part 2 policy-gated (Decisions 3, 4) | Planned |

### REQ-1: Unblock DocTR export for prepared books

Allow `api/export.py` and `core/jobs/handlers/export.py` to export DocTR detection and recognition datasets from `book-labeling-manifest.json` sessions. Freeze verified sealed page image bytes into `BlobStore` using per-page leases rather than reading mutable source paths directly.

### REQ-2: Separate human-gold and LLM-silver provenance

Record `actor` and `provenance_tier` (`human_gold`, `llm_silver`, `mixed`) on word, region, page-kind, glyph, and typography writes, and surface the page and dataset provenance tier in `DoctrExportManifest`. Downstream evaluation splits can then refuse non-gold data deterministically.

### REQ-3: Visual crop, batch writes, and book-wide OCR

Eliminate per-word HTTP amplification and add visual crop retrieval:

1. `GET /api/projects/{project_id}/pages/{page_index}/crop` — return a JPEG or PNG crop for a word (`line_index` + `word_index` or `word_id`), line (`line_index`), confirmed region (`region_id`), or pixel bounding box (`bbox=x,y,width,height`) with clamped `padding` and optional `w` width scaling.
2. `POST /api/projects/{project_id}/pages/{page_index}/words/gt-batch` — atomically validate all targets and apply multiple ground-truth text updates (with optional per-item or batch validation) under one page lock, one generation bump, and one store persist.
3. `POST /api/projects/{project_id}/pages/{page_index}/typography/corrections-batch` — atomically append typography corrections for explicit span overrides and optionally mark all remaining active words regular (`mark_remaining_regular=true`) under one page lock, one journal fsync, and one rollup update.
4. `POST /api/projects/{project_id}/ocr-all` — enqueue a cancellable book-wide `ocr_all` job (HTTP 202 `{job_id}`) with optional `force` and `page_indices`, using verified per-page leases on prepared books and isolating per-page failures.

### REQ-4: Full CLI workflow and thin MCP server

Extend `pdomain-ocr-labeler-control` to cover review queues, page kinds, word ground-truth and validation, typography batch review, glyph marks, image crops, and `save-all`. Ship a thin `pdomain-ocr-labeler-mcp` stdio server backed strictly by the HTTP API.

### REQ-5: Whole-book preparation and export gate parity

Remove or lift the 100-page cap in `api/pgdp.py` (with pagination or chunked preparation as needed) and ensure `export_cli.py` enforces the same text and typography review gates as `api/export.py`.

### REQ-6: Tiered LLM labeling orchestrator

Implement a resumable pipeline that filters out high-confidence matches deterministically, sends diffs and crops to a fast bulk model (Haiku), escalates ambiguous or ornate cases to a stronger model (Sonnet), quarantines low-confidence words, and enforces hard USD and token ceilings.

### REQ-7: Automated verification and live pilot

1. **Part 1 (CI, zero spend):** Add an end-to-end pytest suite driving a mock LLM client through `ocr-all`, `crop`, `gt-batch`, `typography/corrections-batch`, and DocTR export.
2. **Part 2 (live pilot, owner-approved):** Run a 20–50 page pilot against human-gold pages to measure CER/WER, typography F1, region IoU, and USD per page before scaling to full books.

## Owner Policy Decisions Required

The following five decisions govern policy-gated requirements (`REQ-2`, `REQ-6`, and `REQ-7` Part 2). Authorized engineering work (`REQ-1`, `REQ-3`, `REQ-4`, `REQ-5`, and `REQ-7` Part 1) proceeds independently.

1. **Silver-data policy:** May LLM-labeled datasets enter DocTR training directly as train-only `llm_silver` splits, or must model outputs remain proposals that require human spot-checks?
2. **Labeling scope and export gate:** Should the first pass cover OCR text and bounding boxes (plus regions and page kinds) with an explicit typography gate bypass, or require full nine-label inline typography and glyph review?
3. **Spend and model policy:** What per-book and total USD limits apply, which inference path is approved (interactive Haiku + Sonnet, Anthropic Batch API, or a local VLM), and is unattended spend authorized?
4. **Book source priority:** Should the pilot start with the local PGDP corpus (which includes F2/P3 ground truth via `pdomain-source-data`) or raw non-PGDP scans (PDF / Archive.org)?
5. **Orchestrator repository placement:** Should the LLM orchestrator live inside `pdomain-ocr-labeler-spa` as an optional extra, in a sibling CLI (`pdomain-ocr-cli` or `pdomain-source-data`), or as an external agent skill driving MCP?

## Execution Order

1. Complete `REQ-3` (crop, batch GT, batch typography, and `ocr-all` job) with full unit and integration pytest coverage and regenerated OpenAPI types.
2. Complete `REQ-1` (sealed-lease DocTR export for prepared books) and `REQ-5` (whole-book preparation cap and `export_cli.py` gate parity).
3. Complete `REQ-4` (full `pdomain-ocr-labeler-control` commands and thin `pdomain-ocr-labeler-mcp` stdio wrapper) and `REQ-7` Part 1 (mock-LLM CI end-to-end proof).
4. Once the owner settles Decisions 1–5, execute `REQ-2`, `REQ-6`, and `REQ-7` Part 2.
