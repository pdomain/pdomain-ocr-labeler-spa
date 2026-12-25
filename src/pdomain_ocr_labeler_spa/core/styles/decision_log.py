"""Append-only journal of what a person decided about each style proposal.

Modeled on ``core/regions/decision_log.py``: makes a rejection a durable fact
distinct from an unreviewed proposal.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from typing import TYPE_CHECKING, Any, ClassVar

from pdomain_ocr_labeler_spa.core.styles.models import StyleDecision, StyleDisposition

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)


def is_style_undecided(decision: StyleDecision | None) -> bool:
    """Return True when a style proposal has no decision or was reopened."""
    return decision is None or decision.disposition is StyleDisposition.REOPENED


class StyleDecisionLog:
    """Project-local JSONL journal of immutable style decisions."""

    _RELATIVE_PATH: ClassVar[str] = ".pd-pages/style-decisions.jsonl"

    def __init__(self, project_root: Path) -> None:
        self._path = project_root / self._RELATIVE_PATH

    @property
    def path(self) -> Path:
        """The on-disk location of this journal."""
        return self._path

    def append(self, decision: StyleDecision) -> None:
        """Append one decision. Existing records are never rewritten."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(decision.to_dict(), sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)

    def decisions(self) -> list[StyleDecision]:
        """Every decision recorded, in the order they were written."""
        if not self._path.exists():
            return []
        found: list[StyleDecision] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    loaded: Any = json.loads(stripped)
                except json.JSONDecodeError:
                    logger.warning("style-decisions.jsonl: skipping malformed line %d", line_number)
                    continue
                if isinstance(loaded, dict):
                    try:
                        found.append(StyleDecision.from_dict(loaded))
                    except (KeyError, ValueError, TypeError):
                        logger.warning("style-decisions.jsonl: skipping wrong-shaped line %d", line_number)
                        continue
        return found

    def latest_by_proposal(self) -> dict[tuple[str, str], StyleDecision]:
        """Every proposal's most recent decision, keyed by ``(proposal_id, run_id)``."""
        latest: dict[tuple[str, str], StyleDecision] = {}
        for decision in self.decisions():
            latest[decision.proposal_id, decision.run_id] = decision
        return latest

    def decision_for(self, proposal_id: str, *, run_id: str) -> StyleDecision | None:
        """The most recent decision about one proposal within one run."""
        return self.latest_by_proposal().get((proposal_id, run_id))
