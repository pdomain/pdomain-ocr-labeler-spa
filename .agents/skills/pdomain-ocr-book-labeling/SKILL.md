---
name: pdomain-ocr-book-labeling
description: >-
  Run or resume subscription-driven OCR book review and train-only DocTR export for PGDP or local scans
  through the pdomain labeler.
---

# OCR book labeling

Use the existing subscription session to review scan crops and submit train-only `llm_silver` labels. Follow the
[book labeling runbook](../../../docs/runbooks/llm-book-labeling.md) for commands, checkpoints, and export checks.

- Work on the authorized training project and page range. Keep human-gold evaluation projects out of the workflow.
- Use the labeler MCP tools or control CLI for every read and write. Use the agent's own vision on returned images.
  Keep provider SDKs, API keys, and metered model calls out of the workflow.
- Checkpoint each page. Resume from current server state and compare it with the checkpoint before writing.
- Review text, all nine required typography labels, and glyphs on the first pass. A verified text match still needs
  visual typography and glyph review.
- Leave uncertain words pending, record the crop and reason for human review, and withhold incomplete pages from
  export. Verify the saved train-only manifest before handing the dataset off.
