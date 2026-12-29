---
Status: active
Owner: maintainers
Created: 2026-12-29
Last verified: 2026-12-29
Kind: issue
Level: I2
---

# A process crash during a rotation leaves the page image rotated

## Agent Index

- **Kind:** issue
- **Status:** active
- **Level:** I2
- **Last verified:** 2026-12-29
- **Resolution:** Open
- **Severity:** Medium: labels and image no longer match, with no message
- **Affected version:** branch `fix/prefetch-ocr-race`, after `2954a1a8`
- **Read when:** changing rotate, auto-rotate or `core/jobs/handlers/_ocr_commit.py`
- **Search terms:** rotate, crash, power loss, image rotated, boxes misaligned
- **Relates to:** [current state](../context/current-state.md)

## Summary

Rotation replaces the page image on disk before OCR runs on it. A handled failure puts the original back. A killed
process cannot, so the rotated image stays beside the old page's labels.

## Impact

- The stored labels keep their pre-rotation boxes.\n- The original image exists only in the blob store.

## Environment / versions

```text
pdomain-ocr-labeler-spa, Linux, local_doctr or Tesseract engine
```

## Evidence

`rotate_and_commit` writes the rotated file, then runs OCR, and restores from bytes held in memory. No record of the
pending rotation is written to disk.

## Root-cause hypotheses

1. **(Confirmed by reading the code)** The restore depends on the process staying alive.

## Defects to fix

1. Make the rotation recoverable after a restart.

## Next steps

1. Rotate a copy and swap it in at commit, or journal the original image hash and check it at project load.

## What is NOT broken

- Errors, task cancellation and a project switch restore the image.

## Resolution

_Open._
