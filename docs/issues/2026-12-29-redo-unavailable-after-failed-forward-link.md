---
Status: active
Owner: maintainers
Created: 2026-12-29
Last verified: 2026-12-29
Kind: issue
Level: I2
---

# Redo is unavailable when saving the forward link fails

## Agent Index

- **Kind:** issue
- **Status:** active
- **Level:** I2
- **Last verified:** 2026-12-29
- **Resolution:** Open
- **Severity:** Low: the new page cannot be reached again after undo
- **Affected version:** branch `fix/prefetch-ocr-race`, after `2954a1a8`
- **Read when:** changing undo, redo or page lineage
- **Search terms:** redo, superseded_by, mark_superseded, lineage
- **Relates to:** [current state](../context/current-state.md)

## Summary

A re-OCR saves a back link before the project index changes and a forward link after it. The second save is
best-effort. If it fails, undo still works but redo cannot return to the new page.

## Impact

- After an undo, the newer OCR result is not reachable through redo.

## Environment / versions

```text
pdomain-ocr-labeler-spa, Linux, local_doctr or Tesseract engine
```

## Evidence

Make `mark_superseded` raise, rotate a page, undo (succeeds), then redo (refused).

## Root-cause hypotheses

1. **(Confirmed by reading the code)** `_publish_ocr_result` logs a failed forward link and continues, because the
   index already names the new page.

## Defects to fix

1. Repair or retry a missing forward link.

## Next steps

1. At undo, write `superseded_by` if the older page lacks it.

## What is NOT broken

- Undo and the restored labels are unaffected.

## Resolution

_Open._
