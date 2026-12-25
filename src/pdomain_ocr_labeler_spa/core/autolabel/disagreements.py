"""Disagreement classification and structured record builders for auto-labeling."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pdomain_ocr_labeler_spa.core.autolabel.models import (
    ConsensusConfig,
    DisagreementItem,
    DisagreementReason,
    DisagreementTargetKind,
    ModelCandidateOutput,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import NormalizedBBox


def make_disagreement_id(
    proposal_id: str,
    target_kind: DisagreementTargetKind,
    index: int,
    reason: DisagreementReason,
) -> str:
    """Build a deterministic identifier for a disagreement record."""
    return f"{proposal_id}:{target_kind}:{index}:{reason}"


def build_disagreement_item(
    *,
    proposal_id: str,
    page_idx: int,
    target_kind: DisagreementTargetKind,
    index: int,
    reason: DisagreementReason,
    agreement_score: float,
    bbox: NormalizedBBox | None,
    candidates: Sequence[ModelCandidateOutput],
    detail: str = "",
) -> DisagreementItem:
    """Construct a frozen ``DisagreementItem`` with a deterministic identifier."""
    clamped_score = max(0.0, min(1.0, agreement_score))
    return DisagreementItem(
        disagreement_id=make_disagreement_id(proposal_id, target_kind, index, reason),
        page_idx=page_idx,
        proposal_id=proposal_id,
        target_kind=target_kind,
        reason=reason,
        agreement_score=clamped_score,
        bbox=bbox,
        candidates=tuple(candidates),
        detail=detail,
    )


def classify_word_disagreement(
    *,
    model_count: int,
    total_models: int,
    text_similarity: float,
    min_pairwise_iou: float,
    mean_confidence: float,
    config: ConsensusConfig,
) -> DisagreementReason | None:
    """Return the primary disagreement reason for a word cluster, or ``None`` if agreed."""
    if total_models < max(2, config.min_models):
        return "single_model_only"
    if model_count < total_models and model_count / total_models < config.agreement_threshold:
        return "missing_detection"
    if text_similarity < config.text_similarity_threshold:
        return "text_mismatch"
    if min_pairwise_iou < config.bbox_shift_iou_threshold:
        return "bbox_shift"
    if mean_confidence < config.min_confidence:
        return "low_confidence"
    return None


def classify_region_disagreement(
    *,
    model_count: int,
    total_models: int,
    role_agreement: float,
    min_pairwise_iou: float,
    mean_confidence: float,
    config: ConsensusConfig,
) -> DisagreementReason | None:
    """Return the primary disagreement reason for a region cluster, or ``None`` if agreed."""
    if total_models < max(2, config.min_models):
        return "single_model_only"
    if model_count < total_models and model_count / total_models < config.agreement_threshold:
        return "missing_detection"
    if role_agreement < config.agreement_threshold:
        return "label_conflict"
    if min_pairwise_iou < config.bbox_shift_iou_threshold:
        return "bbox_shift"
    if mean_confidence < config.min_confidence:
        return "low_confidence"
    return None


def classify_page_kind_disagreement(
    *,
    present_count: int,
    total_models: int,
    kind_agreement: float,
    mean_confidence: float,
    config: ConsensusConfig,
) -> DisagreementReason | None:
    """Return the primary disagreement reason for page-kind predictions, or ``None`` if agreed."""
    if total_models < max(2, config.min_models):
        return "single_model_only"
    if present_count < total_models and present_count / total_models < config.agreement_threshold:
        return "missing_detection"
    if kind_agreement < config.agreement_threshold:
        return "label_conflict"
    if mean_confidence < config.min_confidence:
        return "low_confidence"
    return None


def summarize_disagreements(
    items: Sequence[DisagreementItem],
) -> dict[DisagreementReason, int]:
    """Count disagreements grouped by reason code."""
    counts: dict[DisagreementReason, int] = {}
    for item in items:
        counts[item.reason] = counts.get(item.reason, 0) + 1
    return counts
