"""Append-only journal of font/italic style proposals and the runs that produced them.

Modeled on ``core/regions/proposal_log.py``: proposals never enter the page
content blob directly, and records are never rewritten.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from typing import TYPE_CHECKING, Any, ClassVar

from pdomain_ocr_labeler_spa.core.styles.models import StyleProposal, StyleProposalRun

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

logger = logging.getLogger(__name__)


class StyleProposalLog:
    """Project-local JSONL journal of immutable style proposals."""

    _RELATIVE_PATH: ClassVar[str] = ".pd-pages/style-proposals.jsonl"

    def __init__(self, project_root: Path) -> None:
        self._path = project_root / self._RELATIVE_PATH

    @property
    def path(self) -> Path:
        """The on-disk location of this journal."""
        return self._path

    def _append(self, records: Sequence[dict[str, Any]]) -> None:
        if not records:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records).encode("utf-8")
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)

    def append_run(self, run: StyleProposalRun) -> None:
        """Record one style proposal run before its proposals are written."""
        self._append([{"kind": "run", "record": run.to_dict()}])

    def append_proposals(self, proposals: Sequence[StyleProposal]) -> None:
        """Append style proposals. Existing records are never touched."""
        self._append([{"kind": "proposal", "record": p.to_dict()} for p in proposals])

    def _read(self) -> list[tuple[int, dict[str, Any]]]:
        if not self._path.exists():
            return []
        records: list[tuple[int, dict[str, Any]]] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    loaded: Any = json.loads(stripped)
                except json.JSONDecodeError:
                    logger.warning("style-proposals.jsonl: skipping malformed line %d", line_number)
                    continue
                if isinstance(loaded, dict):
                    records.append((line_number, loaded))
        return records

    def runs(self) -> list[StyleProposalRun]:
        """Every run recorded, in the order they were written."""
        found: list[StyleProposalRun] = []
        for line_number, entry in self._read():
            if entry.get("kind") != "run":
                continue
            try:
                found.append(StyleProposalRun.from_dict(entry["record"]))
            except (KeyError, ValueError, TypeError):
                logger.warning("style-proposals.jsonl: skipping wrong-shaped line %d", line_number)
                continue
        return found

    def proposals_for_page(self, page_index: int, *, run_id: str | None = None) -> list[StyleProposal]:
        """Proposals for one page, optionally narrowed to a single run."""
        return [
            p
            for p in self.proposals()
            if p.page_index == page_index and (run_id is None or p.run_id == run_id)
        ]

    def proposals(self) -> list[StyleProposal]:
        """Every proposal recorded, across every page and run, read once."""
        found: list[StyleProposal] = []
        for line_number, entry in self._read():
            if entry.get("kind") != "proposal":
                continue
            try:
                found.append(StyleProposal.from_dict(entry["record"]))
            except (KeyError, ValueError, TypeError):
                logger.warning("style-proposals.jsonl: skipping wrong-shaped line %d", line_number)
                continue
        return found
