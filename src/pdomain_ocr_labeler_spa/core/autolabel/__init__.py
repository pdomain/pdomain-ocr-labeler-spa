"""Pure domain logic for multi-model OCR and layout auto-labeling."""

from __future__ import annotations

from pdomain_ocr_labeler_spa.core.autolabel.consensus import (
    compute_iou,
    compute_page_consensus,
    merge_bboxes,
    normalized_edit_similarity,
)
from pdomain_ocr_labeler_spa.core.autolabel.disagreements import (
    build_disagreement_item,
    classify_page_kind_disagreement,
    classify_region_disagreement,
    classify_word_disagreement,
    make_disagreement_id,
    summarize_disagreements,
)
from pdomain_ocr_labeler_spa.core.autolabel.models import (
    ConsensusConfig,
    ConsensusPageKind,
    ConsensusRegion,
    ConsensusWord,
    DisagreementItem,
    DisagreementReason,
    DisagreementTargetKind,
    ModelCandidateOutput,
    PageConsensusResult,
    ProposalStatus,
)

__all__ = [
    "ConsensusConfig",
    "ConsensusPageKind",
    "ConsensusRegion",
    "ConsensusWord",
    "DisagreementItem",
    "DisagreementReason",
    "DisagreementTargetKind",
    "ModelCandidateOutput",
    "PageConsensusResult",
    "ProposalStatus",
    "build_disagreement_item",
    "classify_page_kind_disagreement",
    "classify_region_disagreement",
    "classify_word_disagreement",
    "compute_iou",
    "compute_page_consensus",
    "make_disagreement_id",
    "merge_bboxes",
    "normalized_edit_similarity",
    "summarize_disagreements",
]
