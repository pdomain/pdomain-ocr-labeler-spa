"""Records that keep a machine's font/italic style proposals beside a person's decisions.

Modeled on ``core/regions/models.py``: proposals are immutable once written,
and decisions join a proposal to what a person did with it without mutating
ground-truth ``Word.text_style_labels`` directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class StyleDisposition(StrEnum):
    """What a person decided about one style proposal."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    REOPENED = "reopened"


@dataclass(frozen=True)
class StyleProposal:
    """One word-level font/italic style a machine proposed. Immutable once written."""

    proposal_id: str
    run_id: str
    page_index: int
    line_index: int
    word_index: int
    word_id: str | None
    predicted_label: str
    confidence: float
    source: str = "doctr_font_style"

    def __post_init__(self) -> None:
        if self.page_index < 0:
            raise ValueError(f"page_index must be >= 0, got {self.page_index}")
        if self.line_index < 0:
            raise ValueError(f"line_index must be >= 0, got {self.line_index}")
        if self.word_index < 0:
            raise ValueError(f"word_index must be >= 0, got {self.word_index}")
        if not self.predicted_label:
            raise ValueError("predicted_label must be non-empty")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence {self.confidence} is outside 0.0 to 1.0")

    def to_dict(self) -> dict[str, Any]:
        """Render this proposal as a JSON-serializable mapping."""
        return {
            "proposal_id": self.proposal_id,
            "run_id": self.run_id,
            "page_index": self.page_index,
            "line_index": self.line_index,
            "word_index": self.word_index,
            "word_id": self.word_id,
            "predicted_label": self.predicted_label,
            "confidence": self.confidence,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StyleProposal:
        """Restore a proposal from the mapping produced by :meth:`to_dict`."""
        return cls(
            proposal_id=str(d["proposal_id"]),
            run_id=str(d["run_id"]),
            page_index=int(d["page_index"]),
            line_index=int(d["line_index"]),
            word_index=int(d["word_index"]),
            word_id=str(d["word_id"]) if d.get("word_id") is not None else None,
            predicted_label=str(d["predicted_label"]),
            confidence=float(d["confidence"]),
            source=str(d.get("source", "doctr_font_style")),
        )


@dataclass(frozen=True)
class StyleProposalRun:
    """One pass of a font/italic style classifier."""

    run_id: str
    model_id: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        """Render this run as a JSON-serializable mapping."""
        return {
            "run_id": self.run_id,
            "model_id": self.model_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StyleProposalRun:
        """Restore a run from the mapping produced by :meth:`to_dict`."""
        return cls(
            run_id=str(d["run_id"]),
            model_id=str(d["model_id"]),
            created_at=str(d["created_at"]),
        )


@dataclass(frozen=True)
class StyleDecision:
    """What a person decided about one style proposal."""

    decision_id: str
    run_id: str
    proposal_id: str
    disposition: StyleDisposition
    applied_label: str | None
    actor: str
    decided_at: str

    def __post_init__(self) -> None:
        if self.disposition is StyleDisposition.REOPENED and self.applied_label is not None:
            raise ValueError("a reopened style decision must not set applied_label")
        if self.disposition is StyleDisposition.REJECTED and self.applied_label is not None:
            raise ValueError("a rejected style decision must not set applied_label")

    def to_dict(self) -> dict[str, Any]:
        """Render this decision as a JSON-serializable mapping."""
        return {
            "decision_id": self.decision_id,
            "run_id": self.run_id,
            "proposal_id": self.proposal_id,
            "disposition": self.disposition.value,
            "applied_label": self.applied_label,
            "actor": self.actor,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StyleDecision:
        """Restore a decision from the mapping produced by :meth:`to_dict`."""
        return cls(
            decision_id=str(d["decision_id"]),
            run_id=str(d["run_id"]),
            proposal_id=str(d["proposal_id"]),
            disposition=StyleDisposition(str(d["disposition"])),
            applied_label=str(d["applied_label"]) if d.get("applied_label") is not None else None,
            actor=str(d.get("actor", "default")),
            decided_at=str(d["decided_at"]),
        )
