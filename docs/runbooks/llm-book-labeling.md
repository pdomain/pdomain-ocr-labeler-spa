---
kind: runbook
status: active
owner: maintainers
created: 2026-12-16
last_verified: 2026-12-16
---

# Subscription-driven OCR book labeling

Prepare a book, review scan crops, and export train-only DocTR data through a subscription agent and the labeler API.

## Agent Index

- **Kind:** runbook
- **Status:** active
- **Owner:** maintainers
- **Last verified:** 2026-12-16
- **Read when:** preparing a book for agent labeling, resuming review, or checking a silver export.
- **Search terms:** subscription agent, OCR, PGDP, MCP, crop, llm_silver, typography, glyph, DocTR, train-only.

## Trigger

Use this workflow for Distributed Proofreaders (PGDP) books or local scans approved for automated training labels.
The agent uses its subscription session to see crops and choose labels. All operations go through the running
labeler using MCP or the control CLI. This workflow makes zero direct Anthropic API calls.

## Preconditions

- Confirm the intended training project, source, and page range. Keep human-gold validation and test books in
  separate projects and leave their scans and labels untouched.
- Start a matching labeler server. Use its printed address if it selects a port other than 12080. Prepared books
  require Linux with sealed page leases. Set `PDLABELER_SOURCE_DATA_PYTHON` to the source-data interpreter and
  `PDLABELER_PGDP_CORPUS_ROOT` to the source corpus. The labeler's projects root is the preparation destination.
- Connect the subscription host to `pdomain-ocr-labeler-mcp` over stdio, or run `pdomain-ocr-labeler-control` locally.
  In the host's MCP configuration, run `pdomain-ocr-labeler-mcp --base-url URL --actor subscription-review`.
  From a development checkout, use the `uv run` prefix. MCP tools use underscores, such as `ocr_all` and
  `typography_batch`. Use `job` with the returned job ID to check background work.
- Use a stable actor such as `subscription-review` for the run. MCP applies its configured actor and `llm_silver`.
  For CLI review writes, always pass `--actor subscription-review --provenance-tier llm_silver`. Omitted provenance
  on the HTTP API defaults to human gold.
- Keep a checkpoint outside the project store. Record the server address, project ID, page range, prepare request
  ID, known job IDs, and per-page state. For each page, keep its generation and the word IDs, positions, text,
  and correction IDs needed to compare your writes with the latest server state.

## Steps

### Prepare and run OCR

1. For PGDP, find the catalog project and prepare it with a stable request ID. A resumed prepare uses the same
   ID and the same selection. For a subset, use one `--page` per catalog page key in place of `--all-pages`.
   Read `result.book_path` from the completed job. For a local book, start with the path the server can load.

   ```sh
   pdomain-ocr-labeler-control --base-url "$labeler_url" catalog --query "$book_title"
   pdomain-ocr-labeler-control --base-url "$labeler_url" prepare "$catalog_project_id" \
     --all-pages --request-id "$prepare_request_id" --wait
   pdomain-ocr-labeler-control --base-url "$labeler_url" load "$book_path"
   ```

2. Use `project.project_id` from the load response. Start OCR with `force` omitted so the server skips existing OCR.
   For a subset, pass the authorized zero-based `page_indices` in the JSON body. Save the returned job ID before
   waiting. Inspect `result.failures` on the completed job and keep those pages pending.

   ```sh
   pdomain-ocr-labeler-control --base-url "$labeler_url" ocr-all "$project_id" --wait
   ```

### Review the source and crops

1. Fetch `review-queue` and `page PROJECT INDEX --wait`. Use the full page image to settle page kind if needed.
   For prepared books, get the PGDP formatting and proofreading text with `source-text`. Use the scan to check
   visible text and type. Hold the page if its image has drifted or its layout makes word identities uncertain.
2. Accept an exact, unnormalized match to a trusted source token as text evidence. Require a one-to-one match and
   a real OCR box. Review all other words visually, including unmatched words and normalized matches.
   On local images without trusted source text, review every word against the scan.
3. Inspect line crops for every training word, including exact text matches. Use a padded word or region crop for
   discrepancies, ornate type, and uncertain marks. Compare neighboring words when a tight crop hides context.

   ```sh
   pdomain-ocr-labeler-control --base-url "$labeler_url" crop "$project_id" "$page_index" \
     --line-index "$line_index" --padding 12 --image-format png --output "$crop_png"
   ```

4. For any unresolved word, record its page, stable word ID or position, crop reference, and reason for human
   review. Leave text and glyphs pending. Use a typography override with decision `unusable_image` for an unreadable
   crop or `defer` for an ambiguous word when you can identify the target. Omit spans and label states from those
   overrides. Withhold the page from export until the ambiguity is resolved.

### Submit text, typography, and glyphs

1. Submit clear or corroborated words through `gt-batch`. The `edits` array carries `line_index`, `word_index`,
   `text`, and `validated: true` per word. Use canonical text with ordinary letter sequences for ligatures and
   ordinary `s` for long s. Refresh the page before writing typography or glyphs so their offsets match the saved
   text. Prepared PGDP pages and portable labeling bundles also track imported text review. Use
   `typography-text-head` and pass its `head_token` as `expected_head` to `typography-text-validate`
   with `validated: true` for text you verified.
2. Cover all nine labels on the first pass. Review `italic`, `bold`, `small_caps`, `letter_spaced`, `superscript`,
   `subscript`, `font_blackletter`, `font_antiqua`, and `font_upright_in_italic`. Check `typography-contract` for
   the current taxonomy. The gate requires a positive or negative state for each label.
   See [typography review](../architecture/31-typography-review.md).
3. In `typography-batch`, submit a `word_id` and `approved_edit` decision for each styled word. Supply the
   observed spans with `label_source: "model"` and `confidence_tier: "silver"`. Offsets are half-open grapheme
   positions, and omitted bounds cover the word. If every label has been checked, omit `label_states` to let
   the server derive positive labels from spans and negative labels from their absence.
4. Use `reviewed_regular` without spans for a word after confirming all nine labels are absent. Use
   `mark_remaining_regular: true` only after confirming every remaining active candidate is regular. Keep it
   false on a page with any uninspected or quarantined words, and send explicit decisions for reviewed words.

   ```sh
   pdomain-ocr-labeler-control --base-url "$labeler_url" typography-batch "$project_id" "$page_index" \
     --actor subscription-review --provenance-tier llm_silver --json-file "$typography_json"
   ```

5. Use `glyph PROJECT INDEX LINE WORD` to send `{"annotations": {...}}` for each reviewed word. Record visible
   `ligatures` with a kind and optional half-open `char_span`, `long_s_positions`, and `swash`. Glyph offsets
   use canonical text character positions. Send `{"annotations": {}}` for a checked word with no marks. The
   page-level `llm_silver` provenance records the automated review.
   See [glyph annotations](../architecture/20-glyph-annotations.md).
6. Refetch the page and `typography-review`. Mark it ready in the checkpoint only if text and typography are
   complete and every active word has a non-null glyph annotation.

### Save and export reviewed pages

1. Run `save-all` and wait on its job. Check the job for failures and skipped page indices. Recheck any affected
   page before export.
2. Choose `all_validated` only when every page it can select is ready for this run, including glyph review.
   Otherwise use `current` with an explicit ready `page_index`. Use `dataset_split: "train"` in either case.

   ```sh
   pdomain-ocr-labeler-control --base-url "$labeler_url" save-all "$project_id" --wait
   pdomain-ocr-labeler-control --base-url "$labeler_url" export "$project_id" --wait \
     --actor subscription-review --provenance-tier llm_silver \
     --json '{"scope":"all_validated","page_index":null,"dataset_split":"train"}'
   ```

## Verification

1. Confirm the export job completed with the expected page and word counts. Check `exports PROJECT` for a fresh
   manifest entry with `dataset_split: "train"`, `train_only: true`, and `provenance_tier: "llm_silver"`.
   If a project already has human labels, expect `mixed` and the same train-only restriction.
2. Where the export artifacts are available, spot-check saved recognition text and crop images. Check the exported
   glyph marks in `recognition/glyph_features.json`. Read the training manifest from `doctr-export/`. Keep those
   artifacts together in training storage. Human-gold evaluation has separate `doctr-export-validation/` and
   `doctr-export-test/` roots.
3. Report the export, ready page count, and pending pages with their review reasons. Treat absent or stale manifest
   data as an incomplete handoff even when a job reports success.

## Rollback

Resume from the checkpoint after an interruption. Poll known jobs and refetch page, text, typography, and glyph
state. Compare with the intended updates before retrying any write with an uncertain outcome. Resend only changes
the server has not applied. If another writer changed a page or its word positions, stop that page for human review.

For incorrect labels, withhold the export and correct the affected pages through the labeler under the same
provenance. Keep previous exports out of downstream training until their replacement passes verification.
