---
kind: handoff
status: "active"
created: "2026-12-31"
created_at: "2026-12-31T21:07:48Z"
owner: "CT"
branch: "master"
scope: "llm-suggestion-review"
worktree: "/mnt/work/projects/pdomain/pdomain-ocr-labeler-spa"
base_commit: "0ebfc2db965867a91f44d98608c7165310429b82"
supersedes: ""
handoff_reason: "user_requested"
host: "claude-code"
---

# LLM suggestion review: paused in slice 4 of the refactoring

## Goal

A person labels pages quickly with suggestions from an LLM, in the existing right side panel, and every label keeps a
true record of who made it. The feature is built except for its last two parts. It grew past its size limit, so the
owner chose to split it into modules first. That refactoring has slices 0 to 9. Work stopped in slice 4 because the
owner asked for a pause.

## Done

- The feature on `feat/suggestion-review`: tasks 0 to 9, 11 to 14 and 15a of the plan, with their extra parts.
- Refactoring slices 0, 1, 2, 3a, 3b and 3c: reviewed and merged into that branch at `c58f2a53`. Every edit of words,
  lines, paragraphs, regions and pages now goes through `edit_page`, and character boxes and glyph marks stay with
  their words.
- Slice 4, not reviewed: ten commits on `sr/modules`, `88147eb7` to `4845a6b6`. They cover every item of the brief: the
  refine job, page kind and its marker fix, `/rematch-gt`, the checks of a confirmed line, and a test that lists who
  saves a page.

## Not yet done

- Slice 4: planted faults without a test, the author's report, `just ci`, the slow and integration run, the review, the
  browser tests and the merge.
- Slices 5 to 9: one contract suite in place of the route matrices, page typography, correction bundle, review targets,
  and one random-sequence model.
- Then measured size numbers for the owner, before Task 10 (reviews survive a split or merge) and Task 16 (undo of
  style decisions) are built.
- Task 17: a trial of 20 pages by the owner, the shipped docs, and every ledger line marked "File at Task 17".
- A review of the whole branch, one clean browser run on a quiet machine, and the owner's word on a release.

## Failed approaches

- Joined words can't simply take the marks that the word merge route would give, because that route refuses words with
  boxes or glyph marks. The new match leaves such words apart instead.
- Browser tests on a busy machine fail now and then, on old and new code alike. The test server stops answering for
  seconds while it loads the OCR model. A longer wait in one test would hide this, so none was added.

## Key decisions

- The limit of 32,000 net new lines stands. The feature measured 36,544 before the refactoring, and no raise is approved.
  Each module's own limit is binding.
- `/save`, `save_project`, `reload_ocr` and `persist_alignment` keep calling `save_page_content_to_store` directly.
- An unmarked neighbour of a marked word may lose its source text in a rematch. No mark is lost, and the line shows as
  not matching.
- All other rulings are in the ledger, on lines that start with `Ruling:`.

## Current state

- `master` is 7 commits ahead of its remote, before this handoff. Nothing of the feature is pushed.
- `sr/modules` is at `4845a6b6` and has uncommitted tests in three files, meant to be kept. A copy is in
  `slice-4-uncommitted-tests.patch` in the workspace.
- Source is 54,414 non-blank lines on `sr/modules`, 107 fewer than after slice 3c. `core/page_edit` has 1,463 of 1,550.
- No agent or test run of this work is still going.
- One planted fault, `rematch_layout_not_recorded`, was not noticed and has no test yet. Six others that were not noticed
  at first are what the uncommitted tests are for. Those tests have not been shown to notice them.

## Pointers

Paths are in this repository unless they start with `/`. The workspace is git-ignored: `git clean -fdx` in that worktree
would delete it.

- Workspace: `.worktrees/suggestion-review/.superpowers/sdd/2026-12-29-llm-suggestion-review/`
  - `progress.md`: the ledger. Read it first.
  - `session-state.md`: rules, open questions for the owner and the state of the other repositories.
  - `modularize-plan.md`: the approved plan and the limits.
  - `implementer-rules.md` and `slice-4-brief.md`: what the slice 4 author works from.
- Worktrees: `.worktrees/suggestion-review` for the feature, `.worktrees/sr-modules` for the slices.
- Plan and spec, on the feature branch: `docs/plans/2026-12-29-llm-suggestion-review.md` and
  `docs/specs/2026-12-29-llm-suggestion-review-design.md`.
- Results of the slice 4 author: `/mnt/build-scratch/pdomain-review-20261228/slice-4/`. `plants5.out` has the planted
  faults and `mx.out` the comparison of old and new.
- Browser runs: `/mnt/build-scratch/pdomain-review-20261228/torch-import/compare.sh`.

## Resume steps

1. Read `progress.md` from the line "Slice 4 brief written" on, then `session-state.md`.
2. Check that `sr/modules` is at `4845a6b6` with the three changed test files.
3. Give a fresh implementer the brief and this state. It proves that the uncommitted tests notice their faults, adds a
   test for `rematch_layout_not_recorded` or explains it, commits, runs `AI=1 just ci` and the slow and integration run,
   and writes `slice-4-report.md`.
4. Send `c58f2a53` to the new tip to a fresh reviewer. Name two points: `eb263de3` changed four saved answers although the
   brief said none would change, and `db873d77` added an option to `PageEdit` for sealed pages.
5. Run the browser tests, fast-forward `feat/suggestion-review`, and go on with slice 5.

## Setup & warnings

- Commit in these repositories as ConcaveTrillion. Never use `--no-verify` or a bare `git stash`.
- Leave `tests/e2e` and `tests/integration/test_docker_build.py` out of an implementer's test runs.
- Use `nice -n 19`, at most three processes and a `timeout`. Set `PD_SUITE_DATA_DIR` to a temporary folder for any
  process that builds the app outside `tests/`, or it writes to the real settings.
- `master` still has the bug that deleting all words of a line leaves the marks of later lines on wrong words. Only the
  feature branch has the fix, and it does not repair pages that are already wrong.
