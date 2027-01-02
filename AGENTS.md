---
kind: process
status: active
owner: maintainers
created: 2026-05-09
last_verified: 2027-01-01
---

# pdomain-ocr-labeler-spa

FastAPI + uvicorn backend (`src/pdomain_ocr_labeler_spa/`) and React 19 / Vite / TypeScript /
TanStack Query / Tailwind / Konva frontend (`frontend/`), superseding legacy `pd-ocr-labeler`.
`CLAUDE.md` is a symlink to this file.

## Where truth lives

- **Current state, roadmap & decisions:** `docs/context/current-state.md`,
  `docs/context/intent-map.md`, `docs/context/decisions.md`.
- **Architecture & features:** `docs/architecture/00-overview.md`,
  `docs/architecture/30-repository-boundaries.md`, `docs/features/README.md`,
  [`docs/README.md`](docs/README.md).
- **Open design questions:** [`OPEN_QUESTIONS.md`](OPEN_QUESTIONS.md) — do not resolve unilaterally.
- **Conventions & docs rules:** [CONVENTIONS.md](CONVENTIONS.md),
  [AGENT-PRACTICE-DOCS.md](AGENT-PRACTICE-DOCS.md), [CODEX.md](CODEX.md).
- **Live host/repo facts:** run `knowledge-remember index --project pdomain-ocr-labeler-spa`
  (or `knowledge_index` MCP); do not hardcode versions, host paths, or milestone counts here.

## Repo-specific invariants

- `data-testid` attributes follow the Playwright driver contract in `docs/architecture/13-driver-contract.md`.
- `pdomain-book-tools` is pinned in `pyproject.toml`; do not reach into its internals.
- After FastAPI model changes, run `just openapi-export` to regenerate `frontend/src/api/types.ts`.
- `just build` builds the SPA into `src/pdomain_ocr_labeler_spa/static/` before sdist/wheel;
  the wheel hook rejects a missing bundle.
- Auth, S3, Postgres, and managed-adapter axes are deferred (D-042); do not implement without owner approval.
- Shipped behavior lives in `docs/architecture/` (update to match code with evidence);
  unfinished design stays in `docs/specs/`.
- Local sibling editing uses `just local-dev` and `just local-run` (do not use `just run` in
  local mode — frozen pnpm install discards `pnpm link`).

## Verification gate

- Full gate: `AI=1 just ci` (run `just --list` for other recipes; `AI=1` logs full output to `.ci-ai.log`).
- Use `just` recipes first; never run `python -m pytest` (always `uv run pytest` or `just test`).
