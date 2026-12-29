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

The regression tests in `tests/integration/test_concurrent_ocr_commit.py` reproduce each way the damage happens.

This read-only query lists pages with labeler edits that the project index does not name. Run it on
`<project>/.pd-pages/events.db`, opened as `sqlite3 'file:<path>?mode=ro'`.

```sql
WITH ev AS (
  SELECT replace(originator_id,'-','') id, originator_version v,
         substr(topic, instr(topic,':')+1) t, CAST(state AS TEXT) s FROM stored_events),
base AS (SELECT v, s FROM ev WHERE t='ProjectAggregate.PageReordered' ORDER BY v DESC LIMIT 1),
slots AS (
  SELECT CAST(j.key AS INT) idx, json_extract(j.value,'$._data_') id
    FROM base, json_each(base.s,'$.page_ids') j
  UNION ALL
  SELECT json_extract(s,'$.page_index'), replace(json_extract(s,'$.page_id._data_'),'-','') FROM ev
   WHERE t='ProjectAggregate.PageAdded' AND v > COALESCE((SELECT v FROM base),0))
SELECT slots.idx AS page_index, o.id AS orphan_page_id, slots.id AS indexed_page_id,
       count(*) AS edit_events,
       max(json_extract(o.s,'$.timestamp._data_')) AS last_edit,
       max(json_extract(o.s,'$.timestamp._data_')) > json_extract(cur.s,'$.timestamp._data_') AS edited_after_replacement
  FROM ev o
  JOIN ev born ON born.id=o.id AND born.v=1
  JOIN slots ON slots.idx=json_extract(born.s,'$.record._data_.page_index') AND slots.id<>o.id
  JOIN ev cur ON cur.id=slots.id AND cur.v=1
 WHERE o.t='PageAggregate.LabelerEdited'
 GROUP BY 1,2,3;
```

On 2026-12-29 it was run on 40 test stores. It flagged the project damaged in the audit, where edits were made during
`ocr-all`, and its two copies.

- `edited_after_replacement = 1` is the index fault. Undoing across a re-OCR, editing, then redoing can also cause it.
- `edited_after_replacement = 0` means a later OCR replaced edited work. That can be the old fault or a deliberate
  reload or forced `ocr-all`. Two test stores showed this.

It does not find an image left rotated under old labels.

## Root-cause hypotheses

1. **(Confirmed by reading the code)** The stored index and page aggregates are left as the failed run wrote them.

## Defects to fix

1. There is no command to find or recover orphaned labels.

## Next steps

1. Back up `.pd-pages` and do not prune a project the query flags. Pruning can delete a replaced page's edits 30 days
   after the replacement. It runs on opening only when `PDLABELER_PRUNE_ON_OPEN` is set, or through
   `POST .../maintenance/prune`.
2. Add a command that runs the query and points the index back at the edited page.

## What is NOT broken

- Projects that never ran a re-OCR or rotation while being edited are not affected.

## Resolution

_Open._
