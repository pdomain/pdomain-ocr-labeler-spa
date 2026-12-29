---
Status: active
Owner: maintainers
Created: 2026-12-29
Last verified: 2026-12-29
Kind: issue
Level: I2
---

# Projects already damaged by the re-OCR bugs are not repaired

## Agent Index

- **Kind:** issue
- **Status:** active
- **Level:** I2
- **Last verified:** 2026-12-29
- **Resolution:** Open
- **Severity:** High: hand labels can be missing from a reopened project
- **Affected version:** branch `fix/prefetch-ocr-race`, after `2954a1a8`
- **Read when:** a reopened project is missing labels, or before pruning old page aggregates
- **Search terms:** lost labels, events.db, orphaned page aggregate, prefetch, ocr-all, rotate
- **Relates to:** [current state](../context/current-state.md)

## Summary

Earlier builds could save edits to a page the project index did not name, replace an edited page during a re-OCR, or
leave an image rotated under old labels. The fixes stop new damage. They do not repair existing projects.

## Impact

- Labels may be absent from the UI while their events remain in `events.db`.

## Environment / versions

```text
pdomain-ocr-labeler-spa, Linux, local_doctr or Tesseract engine
```

## Evidence

The regression tests in `tests/integration/test_concurrent_ocr_commit.py` reproduce each way the damage happens. No
query for finding damaged projects has been written or tested.

## Root-cause hypotheses

1. **(Confirmed by reading the code)** The stored index and page aggregates are left as the failed run wrote them.

## Defects to fix

1. There is no way to find or recover orphaned labels.

## Next steps

1. Write a read-only scan of `events.db` for page aggregates with labeler edits that the index and its lineage do
   not reach. Do not prune before running it.

## What is NOT broken

- Projects that never ran a re-OCR or rotation while being edited are not affected.

## Resolution

_Open._
