---
Status: active
Owner: maintainers
Created: 2026-12-29
Last verified: 2026-12-29
Kind: issue
Level: I2
---

# A hung OCR run during a rotation blocks server shutdown with no limit

## Agent Index

- **Kind:** issue
- **Status:** active
- **Level:** I2
- **Last verified:** 2026-12-29
- **Resolution:** Open
- **Severity:** Medium: the server has to be killed
- **Affected version:** branch `fix/prefetch-ocr-race`, after `2954a1a8`
- **Read when:** changing job shutdown or OCR timeouts
- **Search terms:** shutdown hangs, finish_in_thread, rotate, OCR timeout
- **Relates to:** [current state](../context/current-state.md)

## Summary

Shutdown waits for a rotation's OCR thread so that the image can be restored safely. Rotate and auto-rotate run OCR
with no time limit, so a hung run keeps the server from stopping.

## Impact

- Stopping the server hangs.\n- Killing it then leaves the image rotated; see [the crash
  issue](2026-12-29-crash-during-rotation-leaves-image-rotated.md).

## Environment / versions

```text
pdomain-ocr-labeler-spa, Linux, local_doctr or Tesseract engine
```

## Evidence

Hold OCR for 4 seconds during a rotation and stop the server: shutdown returns only after the 4 seconds.

## Root-cause hypotheses

1. **(Confirmed by reading the code)** `finish_in_thread` waits for the thread with no deadline, and a Python thread
   cannot be stopped.

## Defects to fix

1. Bound the wait without restoring an image a thread still reads.

## Next steps

1. Rotate a copy so shutdown can abandon the thread safely.

## What is NOT broken

- A normal OCR run finishes and the image is restored.

## Resolution

_Open._
