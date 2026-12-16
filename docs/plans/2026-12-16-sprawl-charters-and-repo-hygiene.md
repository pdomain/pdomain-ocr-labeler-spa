---
kind: plan
status: active
owner: maintainers
created: 2026-12-16
last_verified: 2026-12-16
---

# Sprawl charters, build-scratch routing, and Git hygiene plan

This plan captures the still-open repository hygiene and governance items from the 2026-12-06 `rs-labeler` close-up handoff (`2026-12-06-124756-rs-labeler-owner-close-up.md`) after the owner's 11 default-port edits (`8080` to `12080`) were landed on `master`.

## Agent Index

- **Kind:** plan
- **Status:** active
- **Owner:** maintainers
- **Last verified:** 2026-12-16
- **Read when:** completing empty Agent Practice Sprawl module charters, adopting build-scratch scripts and worktree hooks, or reviewing remaining legacy worktrees, branches, and stashes in this repository.
- **Search terms:** sprawl charters, owns, agent-practice-sprawl, build-scratch, worktree hook, legacy worktrees, branches, page-kind stash, rs-labeler.

## Goal

Finish the three remaining repository-maintenance items carried forward from the 2026-12-06 `rs-labeler` reconciliation without losing unreviewed work or breaking the `just ci` gate:

1. Fill the eight empty `owns` charter fields in `agent-practice-sprawl.toml` and triage the observe-mode Sprawl findings (module ceilings and `pytest_timeout` hygiene).
2. Review and dispose of the remaining legacy worktrees, unmerged branches, and `feature/page-kind-payload` stash once their owners confirm what to keep or drop.
3. Adopt build-scratch temp routing (`scripts/with-build-scratch`, `scripts/clean-build-scratch`, `scripts/copy-build-scratch-env`, and `just install-worktree-hook`) now that the primary checkout no longer holds the 11 unstaged default-port edits that exempted this repo on 2026-12-05.

Items from the 2026-12-06 handoff that are already closed or tracked elsewhere:

- **Default port `8080` to `12080` (11 owner files):** landed on `master` (keeping `Dockerfile` `ENV PDLABELER_PORT=8080` and `EXPOSE 8080`).
- **`chore/sprawl-setup` and `migrate/agentic-docs-batch12` worktrees and branches:** already merged (`d03d9101`, `117fc24e`) and removed.
- **Task 8 / agent control:** tracked in the [LLM-driven OCR book labeling plan](2026-12-16-llm-book-labeling.md), where live model spend and training ingestion remain gated on owner decisions.

## Architecture

No application runtime behavior changes under this plan. Changes stay in repository governance configuration (`agent-practice-sprawl.toml`), developer build tooling (`justfile`, `scripts/`), and Git ref/worktree cleanup.

## Tech Stack

- **Governance:** `agent-practice-sprawl` (`agent-practice-sprawl.toml`), `agent-practice-docs` (`agent-practice-docs.toml`), `justfile`, and `pytest`.
- **Build scratch:** `BUILD_SCRATCH_ROOT` temp-directory routing scripts following the sibling `pdomain-ops` / `agent-practice-builds` layout.

## Global Constraints

- **Preserve unreviewed work:** Do not delete worktrees with untracked files, unmerged branches, or stashes until their contents are compared against `master` and explicitly approved for disposal.
- **No silent charter edits:** Populate `owns` charters in `agent-practice-sprawl.toml` only through the governed review/approval path; keep Sprawl in `observe` mode until findings are intentionally resolved.
- **Verify through `just ci`:** Every committed repository change must pass `AI=1 just ci` including `agent-practice-docs check --strict` and `agent-practice-sprawl --strict`.

## Remaining work items

### 1. Sprawl module charters and observe-mode findings

Eight modules in `agent-practice-sprawl.toml` still carry `owns = ""`:

- `build_hooks`
- `frontend-src-hooks`
- `frontend`
- `scripts`
- `pdomain_ocr_labeler_spa.adapters`
- `pdomain_ocr_labeler_spa.api`
- `pdomain_ocr_labeler_spa.core`
- `pdomain_ocr_labeler_spa`

Draft ownership statements and 17 PlantUML diagrams already exist in the workspace coordination draft (`docs/coordination/2026-12-05-resume/decisions/rs-labeler.md` under the `pdomain` workspace root). Review and adopt those charters (or updated revisions), and reconcile the observe-mode module ceilings and `pytest_timeout` finding.

### 2. Legacy worktrees, unmerged branches, and stash review

Verified still present on 2026-12-16:

| Ref / location | Head | Status as of 2026-12-16 | Next step |
| --- | --- | --- | --- |
| `.worktrees/architecture-retirement-labeler` (`docs/architecture-retirement-labeler`) | `4b53d3e2` | Merged; untracked `.review/` | Review `.review/`, then decide whether to remove worktree and branch |
| `/mnt/work/worktrees/agent-practices-consumer03.s6R2gU/pdomain-ocr-labeler-spa` | `2b4e6842` (detached) | Merged; 5 untracked coverage files | Review coverage files, then remove worktree |
| `.worktrees/pgdp-mirror-import` (`feat/pgdp-mirror-import`) | `74d71161` | Clean; 2 unmerged commits | Review import/source-layout commits before integrating or dropping |
| `feature/edition-companion-contract` | branch only | 2 unmerged commits | Review lazy companion and single-page relation commits |
| `overnight/2026-07-21-residual-work` | branch only | 25 unmerged commits | Compare against shipped `master` before selecting or dropping |
| `salvage/ship-issue-queued` | branch only | 28 unmerged commits; upstream gone | Keep as recovery reference until explicitly retired |
| `stash@{1}` (`WIP on feature/page-kind-payload`) | `a64be5c` | 6-file saved patch | Compare with shipped page-kind behavior before applying or dropping |

### 3. Build-scratch scripts and worktree hook

Add `scripts/with-build-scratch`, `scripts/clean-build-scratch`, `scripts/copy-build-scratch-env`, `.env.just` ignore/dotenv wiring, and `just install-worktree-hook` (matching `pdomain-ops` and `agent-practice-builds`), then verify with a throwaway worktree so heavy CI runs stay off RAM-backed `/tmp`.
