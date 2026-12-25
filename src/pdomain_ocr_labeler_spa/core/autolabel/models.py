"""Pure domain models for multi-model auto-labeling consensus and disagreements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pdomain_book_contracts.annotation import PageKind, RegionRole

    from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import NormalizedBBox

ProposalStatus = Literal[
    "proposed",
    "auto_applied",
    "disagreed",
    "rejected",
    "needs_review",
    "refused_sealed_eval",
]

DisagreementReason = Literal[
    "text_mismatch",
    "bbox_shift",
    "label_conflict",
    "missing_detection",
    "low_confidence",
    "single_model_only",
]

DisagreementTargetKind = Literal["word", "region", "page_kind", "page"]


def _validate_unit_interval(name: str, value: float) -> None:
    if not 0.0 <= value <= 1.0:
        msg = f"{name} must be within [0.0, 1.0], got {value}"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ConsensusConfig:
    """Thresholds controlling multi-model consensus and disagreement classification."""

    min_models: int = 2
    word_iou_threshold: float = 0.5
    region_iou_threshold: float = 0.5
    bbox_shift_iou_threshold: float = 0.7
    text_similarity_threshold: float = 0.85
    agreement_threshold: float = 0.85
    min_confidence: float = 0.5

    def __post_init__(self) -> None:
        if self.min_models < 1:
            msg = f"min_models must be >= 1, got {self.min_models}"
            raise ValueError(msg)
        _validate_unit_interval("word_iou_threshold", self.word_iou_threshold)
        _validate_unit_interval("region_iou_threshold", self.region_iou_threshold)
        _validate_unit_interval("bbox_shift_iou_threshold", self.bbox_shift_iou_threshold)
        _validate_unit_interval("text_similarity_threshold", self.text_similarity_threshold)
        _validate_unit_interval("agreement_threshold", self.agreement_threshold)
        _validate_unit_interval("min_confidence", self.min_confidence)


@dataclass(frozen=True, slots=True)
class ModelCandidateOutput:
    """Single model's competing output attached to a disagreement record."""

    model_id: str
    text: str = ""
    role: RegionRole | None = None
    page_kind: PageKind | None = None
    bbox: NormalizedBBox | None = None
    confidence: float = 0.0


@dataclass(frozen=True, slots=True)
class DisagreementItem:
    """Structured non-consensus item surfaced to the review queue."""

    disagreement_id: str
    page_idx: int
    proposal_id: str
    target_kind: DisagreementTargetKind
    reason: DisagreementReason
    agreement_score: float
    bbox: NormalizedBBox | None
    candidates: tuple[ModelCandidateOutput, ...]
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ConsensusWord:
    """Word transcription backed by multi-model consensus."""

    text: str
    bbox: NormalizedBBox
    confidence: float
    agreement_score: float
    supporting_models: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConsensusRegion:
    """Layout region backed by multi-model consensus."""

    role: RegionRole
    bbox: NormalizedBBox
    confidence: float
    agreement_score: float
    supporting_models: tuple[str, ...]
    text: str = ""


@dataclass(frozen=True, slots=True)
class ConsensusPageKind:
    """Page-kind classification backed by multi-model consensus."""

    kind: PageKind
    confidence: float
    agreement_score: float
    supporting_models: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PageConsensusResult:
    """Complete consensus verdict and disagreement list for one page."""

    proposal_id: str
    page_idx: int
    model_ids: tuple[str, ...]
    status: ProposalStatus
    can_auto_apply: bool
    agreement_score: float
    words: tuple[ConsensusWord, ...] = ()
    regions: tuple[ConsensusRegion, ...] = ()
    page_kind: ConsensusPageKind | None = None
    disagreements: tuple[DisagreementItem, ...] = ()
