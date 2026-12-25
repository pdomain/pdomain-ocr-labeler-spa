---
kind: feature
status: active
owner: maintainers
created: 2026-12-25
last_verified: 2026-12-25
---

# Control CLI

## Sub-features

- `feat.cli-ui-version` (`human`, `llm`, `cli`) — Report the installed `pdomain-ocr-labeler-ui` version.
- `feat.cli-control-help` (`human`, `llm`, `cli`) — Expose `pdomain-ocr-labeler-control` subcommands
  for scripted and LLM-driven labeling.

## How to get to it

- Run `uv run pdomain-ocr-labeler-ui --version` or `uv run pdomain-ocr-labeler-control --help`.

## Driving it

```sh verify feat.cli-ui-version
uv run pdomain-ocr-labeler-ui --version
```

```sh verify feat.cli-control-help
uv run pdomain-ocr-labeler-control --help
```

## Gotchas

- Always invoke via `uv run` (or `just`) rather than bare `python` so the project virtual environment is active.
