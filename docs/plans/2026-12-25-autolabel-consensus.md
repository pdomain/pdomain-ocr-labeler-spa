---
kind: plan
status: active
owner: maintainers
created: 2026-12-25
last_verified: 2026-12-25
---

# Multi-model OCR and layout auto-labeler plan

This plan turns approved design brief `b-20261225-1121-8599` (handoff `h-20261225-1036-9a52`) into six small, buildable implementation units. It adds a local and cloud vision-LLM auto-labeler with two-or-more model consensus, cross-page book context, append-only proposal persistence, and strict provenance isolation.

## Agent Index

- **Kind:** plan
- **Status:** active
- **Owner:** maintainers
- **Last verified:** 2026-12-25
- **Read when:** implementing or reviewing vision-LLM adapters, multi-model consensus auto-labeling, cross-page book context synthesis, `.pd-pages/autolabel-proposals.jsonl`, or the `api/autolabel.py` job and CLI/MCP wrappers.
- **Search terms:** autolabel, consensus, vision_llm, IVisionModelRunner, Ollama, vLLM, book context, disagreement queue, autolabel-proposals.jsonl, llm_silver, sealed eval pages, b-20261225-1121-8599, h-20261225-1036-9a52.

## Goal

Automate first-pass OCR transcription and layout labeling across a book by running two or more independent vision-language models (local Ollama/vLLM or cloud providers), synthesizing cross-page book context, and auto-applying only high-consensus labels under `llm_silver` provenance while routing disagreements to the existing review queue.

## Module boundaries and sprawl compliance

This design fits `agent-practice-sprawl.toml` without adding external services or breaking module capabilities:

- **`src/pdomain_ocr_labeler_spa/adapters/vision_llm/`** (`capabilities = ["network"]`): Owns all HTTP clients, provider authentication, retries, rate limits, and response parsing/clamping at the adapter edge.
- **`src/pdomain_ocr_labeler_spa/core/autolabel/`** (`capabilities = []`): Pure domain logic with zero network capability. Owns consensus scoring, disagreement surfacing, cross-page book-context synthesis, proposal log serialization, and provenance/eval-split guards.
- **`src/pdomain_ocr_labeler_spa/api/autolabel.py`** + **`core/jobs/handlers/autolabel.py`**: Owns HTTP route validation, job submission on `JobRunner`, and progress/result reporting.
- **`src/pdomain_ocr_labeler_spa/control_cli.py`** and **`src/pdomain_ocr_labeler_spa/mcp_server.py`**: Remain thin HTTP wrappers over `api/autolabel.py` with zero duplicated domain logic.

## 1. Vision-LLM adapters (`adapters/vision_llm/`)

All model execution sits behind a narrow `Protocol` so `core/autolabel/` never imports HTTP libraries or provider SDKs.

### Protocol and edge types

- `IVisionModelRunner` (in `adapters/vision_llm/protocol.py`):
  - `model_id: str` — canonical provider/model identifier (for example `ollama:qwen2.5vl:7b`, `vllm:internvl2.5-8b`, `openai:gpt-4o`, `anthropic:claude-sonnet-4-5`).
  - `async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse` — accepts a single page image payload (bytes + dimensions), optional `BookContextSummary`, and target task flags (`ocr`, `layout`, `page_kind`).
  - `async def health_check(self) -> AdapterHealth` — verifies endpoint reachability and model availability without mutating state.
- **Adapter-edge clamping (`adapters/vision_llm/parsing.py`)**:
  - Parses raw JSON/structured model output into frozen dataclasses.
  - Clamps normalized bounding boxes strictly into `[0.0, 1.0]` with `x0 < x1` and `y0 < y1`; drops degenerate boxes and records a warning count.
  - Normalizes confidence scores into `[0.0, 1.0]`, truncates runaway strings, and validates region/page-kind labels against the repository's canonical label vocabulary before returning to `core/`.

### Concrete adapters

- **Local OpenAI-compatible adapter (`adapters/vision_llm/openai_compat.py`)**:
  - Talks to Ollama (`/v1/chat/completions`) and vLLM (`/v1/chat/completions`) over `httpx.AsyncClient` with configurable base URL, timeout, concurrency semaphore, and bounded exponential backoff.
  - Supports image encoding as base64 data URLs with deterministic temperature (`0.0` default) and JSON schema response format where supported.
- **Cloud adapters (`adapters/vision_llm/cloud.py`)**:
  - Thin provider adapters for Anthropic Messages API and OpenAI Responses/Chat API, reading credentials from `settings.py` / environment variables only.
  - Never invoked unless explicitly configured in the job request; default profiles remain local-first.
- **Registry (`adapters/vision_llm/registry.py`)**:
  - Resolves configured runner specs from `settings.py` and job parameters into concrete `IVisionModelRunner` instances.

## 2. Consensus and cross-page book context (`core/autolabel/`)

`core/autolabel/` is pure Python with no network imports and no direct file writes outside the explicit proposal store interface.

### Two-or-more model consensus (`core/autolabel/consensus.py`)

- **Minimum quorum:** Requires at least 2 distinct `model_id` responses per page to auto-apply; single-model runs may still emit proposals marked `needs_review` but never auto-apply.
- **Word/line text consensus:** Aligns candidate transcriptions by spatial IoU (configurable threshold, default `>= 0.5`) and computes normalized edit-similarity agreement across models.
- **Layout and page-kind consensus:** Matches predicted regions by class and IoU; requires unanimous or quorum-threshold agreement (`agreement_score >= threshold`, default `0.85`) for auto-apply.
- **Disagreement surfacing (`core/autolabel/disagreements.py`)**:
  - Classifies every non-consensus item by reason (`text_mismatch`, `bbox_shift`, `label_conflict`, `missing_detection`, `low_confidence`, `single_model_only`).
  - Emits structured `DisagreementItem` records linked to `page_idx`, `proposal_id`, and competing model outputs so they surface directly in the existing review queue (`api/review_queue.py`) for human or agent resolution.

### Cross-page book context (`core/autolabel/book_context.py`)

A two-pass book-level synthesizer captures recurring book structure that single-page prompts miss:

1. **Pass 1 (sampling/extraction):** Collects lightweight structural signals across the book (top/bottom margin bands, page numbers, heading candidates, repeated boilerplate).
2. **Context synthesis:** Pure deterministic aggregation produces a `BookContextSummary` covering:
   - **Running headers and footers:** Recurring text and vertical band coordinates across odd/even (recto/verso) pages.
   - **Page number patterns:** Position (top-outer, bottom-center), numeral style (Arabic vs. Roman), and monotonic sequence expectations.
   - **Chapter headings:** Typography/position templates and detected chapter title sequence.
   - **Recurring patterns:** Repeated decorative rules, drop-cap conventions, marginalia columns, or front/back-matter transitions.
3. **Pass 2 (context-conditioned labeling):** Feeds the compact `BookContextSummary` into `VisionLabelRequest` so each model labels pages consistently with the book's established conventions.

## 3. API, JobRunner, CLI, and MCP orchestration

### HTTP API (`src/pdomain_ocr_labeler_spa/api/autolabel.py`)

Mounted under `/api/projects/{project_id}/autolabel`:

- `POST /api/projects/{project_id}/autolabel/run` — validates model list (`>= 2` models for auto-apply), page range, consensus threshold, and `auto_apply` flag; enqueues an `autolabel` job on `JobRunner` and returns `202 Accepted` with `job_id`.
- `GET /api/projects/{project_id}/autolabel/proposals` — lists append-only proposal records filtered by `page_idx`, `run_id`, or `status` (`proposed`, `auto_applied`, `disagreed`, `rejected`).
- `GET /api/projects/{project_id}/autolabel/disagreements` — returns unresolved disagreement items for the project or a specific run.
- `POST /api/projects/{project_id}/autolabel/proposals/{proposal_id}/apply` — explicitly applies a reviewed proposal through the standard page-store write path under `llm_silver` (or `human_gold` when approved by a human actor).

### Job handler (`src/pdomain_ocr_labeler_spa/core/jobs/handlers/autolabel.py`)

- Registered with `JobRunner` alongside `ocr_all.py`, `propose_page_kinds.py`, and `propose_regions.py`.
- Emits per-page progress events (Pass 1 context synthesis -> Pass 2 model inference -> consensus -> proposal append -> optional auto-apply).
- Respects cancellation tokens between pages and persists partial proposals append-only so interrupted runs are resumable without re-running completed pages.

### Thin CLI and MCP wrappers

- **`control_cli.py`**: Adds `autolabel run`, `autolabel proposals`, `autolabel disagreements`, and `autolabel apply` subcommands that call the HTTP endpoints above and format JSON/table output.
- **`mcp_server.py`**: Adds `autolabel_run`, `autolabel_proposals`, `autolabel_disagreements`, and `autolabel_apply` tools forwarding directly to the FastAPI HTTP API.

## 4. Trust boundaries and safety invariants

1. **Adapter-edge validation:** Untrusted model output is parsed, schema-validated, and geometry-clamped in `adapters/vision_llm/parsing.py` before entering `core/autolabel/`.
2. **Append-only proposal log:** All raw model candidates and consensus verdicts are appended as immutable JSONL records to `.pd-pages/autolabel-proposals.jsonl` (via `core/autolabel/proposal_store.py`). Auto-labeling **never** mutates page blobs directly.
3. **Controlled auto-apply with `llm_silver` provenance:** When `auto_apply=True` and `agreement_score >= threshold` with `>= 2` models, the handler applies labels through the existing `LabelerPageStore` / `label_provenance.py` write path, stamping `provenance_tier = "llm_silver"` and recording the contributing `model_ids` and `proposal_id` in `actor`/metadata.
4. **Refusal on sealed eval pages:** Before writing proposals or auto-applying any label, the handler checks `label_provenance.py` split/eval guards. Any page belonging to a sealed `validation` or `test` human-gold eval split is refused with an explicit `EvalSplitProtectedError` (HTTP `409 Conflict` on direct apply; skipped and recorded as `refused_sealed_eval` in batch runs).
5. **Disagreement isolation:** Items below consensus threshold are never auto-applied; they remain in `.pd-pages/autolabel-proposals.jsonl` with `status = "disagreed"` and are surfaced in the review queue.

## 5. Implementation plan — 6 buildable units

Each unit is sized for a single focused PR/dispatch with clear write paths and automated verification.

### Unit 1: Vision-LLM protocol, edge parser, and local OpenAI-compat adapter

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/__init__.py`
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/protocol.py`
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/parsing.py`
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/openai_compat.py`
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/registry.py`
  - `src/pdomain_ocr_labeler_spa/settings.py`
  - `tests/unit/adapters/vision_llm/test_parsing.py`
  - `tests/unit/adapters/vision_llm/test_openai_compat.py`
- **Verification:**
  - Unit tests for malformed JSON, out-of-bounds bbox clamping, degenerate box dropping, unknown label rejection, and `httpx` mock-transport contract tests for Ollama/vLLM responses and retry/timeout handling.
  - `uv run pytest tests/unit/adapters/vision_llm/` + `AI=1 just check`.

### Unit 2: Cloud vision-LLM adapters (Anthropic and OpenAI)

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/cloud.py`
  - `src/pdomain_ocr_labeler_spa/adapters/vision_llm/registry.py`
  - `tests/unit/adapters/vision_llm/test_cloud.py`
- **Verification:**
  - Mock-transport contract tests verifying request payloads, credential-missing failure behavior, rate-limit backoff, and identical `VisionLabelResponse` output normalization against `IVisionModelRunner`.
  - `uv run pytest tests/unit/adapters/vision_llm/` + `AI=1 just check`.

### Unit 3: Pure consensus engine and disagreement surfacing

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/core/autolabel/__init__.py`
  - `src/pdomain_ocr_labeler_spa/core/autolabel/models.py`
  - `src/pdomain_ocr_labeler_spa/core/autolabel/consensus.py`
  - `src/pdomain_ocr_labeler_spa/core/autolabel/disagreements.py`
  - `tests/unit/core/autolabel/test_consensus.py`
  - `tests/unit/core/autolabel/test_disagreements.py`
- **Verification:**
  - Pure unit tests covering 2-model and 3-model agreement, IoU matching, edit-similarity thresholds, single-model non-auto-apply enforcement, and every disagreement reason code.
  - Assert zero network imports in `core/autolabel/` (sprawl capability check).
  - `uv run pytest tests/unit/core/autolabel/` + `AI=1 just check`.

### Unit 4: Cross-page book context synthesizer

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/core/autolabel/book_context.py`
  - `tests/unit/core/autolabel/test_book_context.py`
- **Verification:**
  - Deterministic unit tests on synthetic multi-page books verifying recto/verso running headers and footers, Arabic/Roman page-number sequences, chapter heading detection, and recurring pattern extraction.
  - `uv run pytest tests/unit/core/autolabel/test_book_context.py` + `AI=1 just check`.

### Unit 5: Append-only proposal store, provenance/eval-split guard, and JobRunner handler

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/core/autolabel/proposal_store.py`
  - `src/pdomain_ocr_labeler_spa/core/jobs/handlers/autolabel.py`
  - `src/pdomain_ocr_labeler_spa/bootstrap.py`
  - `tests/unit/core/autolabel/test_proposal_store.py`
  - `tests/integration/test_autolabel_job.py`
- **Verification:**
  - Unit tests verifying append-only JSONL writes to `.pd-pages/autolabel-proposals.jsonl`, crash-safe partial reads, and no direct page-blob mutation.
  - Integration tests using fake `IVisionModelRunner` instances verifying two-pass book-context execution, `llm_silver` provenance stamping on auto-applied pages, disagreement retention, cancellation/resume, and strict refusal on sealed `validation`/`test` eval pages.
  - `uv run pytest tests/unit/core/autolabel/ tests/integration/test_autolabel_job.py` + `AI=1 just check`.

### Unit 6: FastAPI router, OpenAPI export, and thin CLI/MCP wrappers

- **Write paths:**
  - `src/pdomain_ocr_labeler_spa/api/autolabel.py`
  - `src/pdomain_ocr_labeler_spa/api/review_queue.py`
  - `src/pdomain_ocr_labeler_spa/bootstrap.py`
  - `src/pdomain_ocr_labeler_spa/control_cli.py`
  - `src/pdomain_ocr_labeler_spa/mcp_server.py`
  - `frontend/src/api/types.ts` (regenerated via `just openapi-export`)
  - `tests/unit/api/test_autolabel_api.py`
  - `tests/unit/test_control_cli.py`
  - `tests/integration/test_autolabel_mock_e2e.py`
- **Verification:**
  - API unit tests for route validation, `409 Conflict` on sealed eval pages, proposal listing, disagreement surfacing in review queue, and explicit apply.
  - Mock-E2E integration test driving `control_cli.py` and `mcp_server.py` against the FastAPI app with two fake `IVisionModelRunner` backends from job submission through proposal inspection and `llm_silver` apply.
  - `just openapi-export` + `uv run pytest tests/unit/api/test_autolabel_api.py tests/integration/test_autolabel_mock_e2e.py` + `AI=1 just check`.

## Complexity budget

| item | budget | planned | over by | reason |
| --- | --- | --- | --- | --- |
| new modules or packages | 3 | 3 | 0 | `adapters/vision_llm/`, `core/autolabel/`, and `api/autolabel.py` (+ `core/jobs/handlers/autolabel.py`) |
| new external services or daemons | 0 | 0 | 0 | Runs in-process inside FastAPI + `JobRunner`; connects to user-configured Ollama/vLLM or cloud endpoints |
| new protocols or wire formats | 1 | 1 | 0 | Append-only JSONL schema for `.pd-pages/autolabel-proposals.jsonl` |
| new abstraction layers or wrappers | 1 | 1 | 0 | Narrow `IVisionModelRunner` protocol isolating network adapters from pure `core/autolabel/` |
| new lines | 2400 | 2000 | 0 | Six bounded units with unit, contract, integration, and mock-E2E tests |
