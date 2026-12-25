"""Pure 2+ model consensus engine for OCR words, layout regions, and page kinds.

Zero network capability: operates strictly on frozen ``VisionLabelResponse``
values already clamped at the adapter edge.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from typing import TYPE_CHECKING

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import NormalizedBBox
from pdomain_ocr_labeler_spa.core.autolabel.disagreements import (
    build_disagreement_item,
    classify_page_kind_disagreement,
    classify_region_disagreement,
    classify_word_disagreement,
)
from pdomain_ocr_labeler_spa.core.autolabel.models import (
    ConsensusConfig,
    ConsensusPageKind,
    ConsensusRegion,
    ConsensusWord,
    DisagreementItem,
    ModelCandidateOutput,
    PageConsensusResult,
    ProposalStatus,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pdomain_book_contracts.annotation import PageKind, RegionRole

    from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
        VisionLabelResponse,
        VisionRegionCandidate,
        VisionWordCandidate,
    )

_AUTO_APPLY_MIN_MODELS = 2


def compute_iou(first: NormalizedBBox, second: NormalizedBBox) -> float:
    """Compute intersection-over-union for two normalized bounding boxes."""
    inter_x0 = max(first.x0, second.x0)
    inter_y0 = max(first.y0, second.y0)
    inter_x1 = min(first.x1, second.x1)
    inter_y1 = min(first.y1, second.y1)
    inter_w = max(0.0, inter_x1 - inter_x0)
    inter_h = max(0.0, inter_y1 - inter_y0)
    inter_area = inter_w * inter_h
    if inter_area <= 0.0:
        return 0.0
    area_a = max(0.0, first.x1 - first.x0) * max(0.0, first.y1 - first.y0)
    area_b = max(0.0, second.x1 - second.x0) * max(0.0, second.y1 - second.y0)
    union_area = area_a + area_b - inter_area
    if union_area <= 0.0:
        return 0.0
    return inter_area / union_area


def merge_bboxes(boxes: Sequence[NormalizedBBox]) -> NormalizedBBox:
    """Return the element-wise mean bounding box clamped to ``[0.0, 1.0]``."""
    if not boxes:
        msg = "merge_bboxes requires at least one bounding box"
        raise ValueError(msg)
    count = float(len(boxes))
    x0 = max(0.0, min(1.0, sum(box.x0 for box in boxes) / count))
    y0 = max(0.0, min(1.0, sum(box.y0 for box in boxes) / count))
    x1 = max(0.0, min(1.0, sum(box.x1 for box in boxes) / count))
    y1 = max(0.0, min(1.0, sum(box.y1 for box in boxes) / count))
    return NormalizedBBox(x0=x0, y0=y0, x1=x1, y1=y1)


def _levenshtein_distance(first: str, second: str) -> int:
    if first == second:
        return 0
    if not first:
        return len(second)
    if not second:
        return len(first)
    if len(first) < len(second):
        first, second = second, first
    previous = list(range(len(second) + 1))
    for i, char_a in enumerate(first, start=1):
        current = [i]
        for j, char_b in enumerate(second, start=1):
            cost = 0 if char_a == char_b else 1
            current.append(
                min(
                    current[j - 1] + 1,
                    previous[j] + 1,
                    previous[j - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def normalized_edit_similarity(first: str, second: str) -> float:
    """Compute normalized Levenshtein similarity in ``[0.0, 1.0]``."""
    if not first and not second:
        return 1.0
    max_len = max(len(first), len(second))
    distance = _levenshtein_distance(first, second)
    return max(0.0, 1.0 - (distance / max_len))


def _min_pairwise_iou(boxes: Sequence[NormalizedBBox]) -> float:
    if len(boxes) <= 1:
        return 1.0
    min_iou = 1.0
    for idx, box_a in enumerate(boxes):
        for box_b in boxes[idx + 1 :]:
            min_iou = min(min_iou, compute_iou(box_a, box_b))
    return min_iou


def _mean_pairwise_text_similarity(texts: Sequence[str]) -> float:
    if len(texts) <= 1:
        return 1.0
    total = 0.0
    pairs = 0
    for idx, text_a in enumerate(texts):
        for text_b in texts[idx + 1 :]:
            total += normalized_edit_similarity(text_a, text_b)
            pairs += 1
    return total / pairs if pairs else 1.0


def _pick_canonical_text(items: Sequence[tuple[str, float]]) -> str:
    counts = Counter(text for text, _ in items)
    conf_sums: dict[str, float] = {}
    for text, confidence in items:
        conf_sums[text] = conf_sums.get(text, 0.0) + confidence
    return max(
        counts,
        key=lambda text: (counts[text], conf_sums[text] / counts[text], text),
    )


def _default_proposal_id(page_idx: int, model_ids: Sequence[str]) -> str:
    joined = ",".join(sorted(model_ids))
    digest = hashlib.sha256(f"{page_idx}:{joined}".encode()).hexdigest()[:12]
    return f"prop-p{page_idx}-{digest}"


def _cluster_words(
    responses: Sequence[VisionLabelResponse],
    iou_threshold: float,
) -> list[list[tuple[str, VisionWordCandidate]]]:
    clusters: list[list[tuple[str, VisionWordCandidate]]] = []
    for response in responses:
        for word in response.words:
            best_idx: int | None = None
            best_iou = -1.0
            for idx, cluster in enumerate(clusters):
                if any(model_id == response.model_id for model_id, _ in cluster):
                    continue
                cluster_box = merge_bboxes([cand.bbox for _, cand in cluster])
                iou = compute_iou(word.bbox, cluster_box)
                if iou >= iou_threshold and iou > best_iou:
                    best_iou = iou
                    best_idx = idx
            if best_idx is None:
                clusters.append([(response.model_id, word)])
            else:
                clusters[best_idx].append((response.model_id, word))
    return clusters


def _cluster_regions(
    responses: Sequence[VisionLabelResponse],
    iou_threshold: float,
) -> list[list[tuple[str, VisionRegionCandidate]]]:
    clusters: list[list[tuple[str, VisionRegionCandidate]]] = []
    for response in responses:
        for region in response.regions:
            best_idx: int | None = None
            best_iou = -1.0
            for idx, cluster in enumerate(clusters):
                if any(model_id == response.model_id for model_id, _ in cluster):
                    continue
                cluster_box = merge_bboxes([cand.bbox for _, cand in cluster])
                iou = compute_iou(region.bbox, cluster_box)
                if iou >= iou_threshold and iou > best_iou:
                    best_iou = iou
                    best_idx = idx
            if best_idx is None:
                clusters.append([(response.model_id, region)])
            else:
                clusters[best_idx].append((response.model_id, region))
    return clusters


def _evaluate_words(
    *,
    responses: Sequence[VisionLabelResponse],
    proposal_id: str,
    page_idx: int,
    config: ConsensusConfig,
) -> tuple[tuple[ConsensusWord, ...], list[DisagreementItem], list[float]]:
    total_models = len(responses)
    clusters = _cluster_words(responses, config.word_iou_threshold)
    consensus_words: list[ConsensusWord] = []
    disagreements: list[DisagreementItem] = []
    scores: list[float] = []

    for idx, cluster in enumerate(clusters):
        boxes = [cand.bbox for _, cand in cluster]
        texts = [cand.text for _, cand in cluster]
        confidences = [cand.confidence for _, cand in cluster]
        merged_box = merge_bboxes(boxes)
        coverage = len(cluster) / total_models
        text_sim = _mean_pairwise_text_similarity(texts)
        min_iou = _min_pairwise_iou(boxes)
        mean_conf = sum(confidences) / len(confidences)
        agreement_score = coverage * text_sim
        scores.append(agreement_score)

        reason = classify_word_disagreement(
            model_count=len(cluster),
            total_models=total_models,
            text_similarity=text_sim,
            min_pairwise_iou=min_iou,
            mean_confidence=mean_conf,
            config=config,
        )
        if reason is not None or agreement_score < config.agreement_threshold:
            effective_reason = reason if reason is not None else "text_mismatch"
            candidates = [
                ModelCandidateOutput(
                    model_id=model_id,
                    text=cand.text,
                    bbox=cand.bbox,
                    confidence=cand.confidence,
                )
                for model_id, cand in cluster
            ]
            disagreements.append(
                build_disagreement_item(
                    proposal_id=proposal_id,
                    page_idx=page_idx,
                    target_kind="word",
                    index=idx,
                    reason=effective_reason,
                    agreement_score=agreement_score,
                    bbox=merged_box,
                    candidates=candidates,
                    detail=(
                        f"coverage={len(cluster)}/{total_models}, "
                        f"text_sim={text_sim:.2f}, min_iou={min_iou:.2f}, conf={mean_conf:.2f}"
                    ),
                )
            )
        else:
            canonical_text = _pick_canonical_text([(cand.text, cand.confidence) for _, cand in cluster])
            consensus_words.append(
                ConsensusWord(
                    text=canonical_text,
                    bbox=merged_box,
                    confidence=mean_conf,
                    agreement_score=agreement_score,
                    supporting_models=tuple(model_id for model_id, _ in cluster),
                )
            )

    return tuple(consensus_words), disagreements, scores


def _evaluate_regions(
    *,
    responses: Sequence[VisionLabelResponse],
    proposal_id: str,
    page_idx: int,
    config: ConsensusConfig,
) -> tuple[tuple[ConsensusRegion, ...], list[DisagreementItem], list[float]]:
    total_models = len(responses)
    clusters = _cluster_regions(responses, config.region_iou_threshold)
    consensus_regions: list[ConsensusRegion] = []
    disagreements: list[DisagreementItem] = []
    scores: list[float] = []

    for idx, cluster in enumerate(clusters):
        boxes = [cand.bbox for _, cand in cluster]
        roles = [cand.role for _, cand in cluster]
        confidences = [cand.confidence for _, cand in cluster]
        merged_box = merge_bboxes(boxes)
        coverage = len(cluster) / total_models
        role_counts = Counter(roles)
        top_role: RegionRole = max(
            role_counts,
            key=lambda role: (role_counts[role], str(role)),
        )
        role_agreement = role_counts[top_role] / len(cluster)
        min_iou = _min_pairwise_iou(boxes)
        mean_conf = sum(confidences) / len(confidences)
        agreement_score = coverage * role_agreement
        scores.append(agreement_score)

        reason = classify_region_disagreement(
            model_count=len(cluster),
            total_models=total_models,
            role_agreement=role_agreement,
            min_pairwise_iou=min_iou,
            mean_confidence=mean_conf,
            config=config,
        )
        if reason is not None or agreement_score < config.agreement_threshold:
            effective_reason = reason if reason is not None else "label_conflict"
            candidates = [
                ModelCandidateOutput(
                    model_id=model_id,
                    role=cand.role,
                    text=cand.text,
                    bbox=cand.bbox,
                    confidence=cand.confidence,
                )
                for model_id, cand in cluster
            ]
            disagreements.append(
                build_disagreement_item(
                    proposal_id=proposal_id,
                    page_idx=page_idx,
                    target_kind="region",
                    index=idx,
                    reason=effective_reason,
                    agreement_score=agreement_score,
                    bbox=merged_box,
                    candidates=candidates,
                    detail=(
                        f"coverage={len(cluster)}/{total_models}, "
                        f"role_agreement={role_agreement:.2f}, "
                        f"min_iou={min_iou:.2f}, conf={mean_conf:.2f}"
                    ),
                )
            )
        else:
            supporting_texts = [(cand.text, cand.confidence) for _, cand in cluster if cand.text]
            canonical_text = _pick_canonical_text(supporting_texts) if supporting_texts else ""
            consensus_regions.append(
                ConsensusRegion(
                    role=top_role,
                    bbox=merged_box,
                    confidence=mean_conf,
                    agreement_score=agreement_score,
                    supporting_models=tuple(model_id for model_id, _ in cluster),
                    text=canonical_text,
                )
            )

    return tuple(consensus_regions), disagreements, scores


def _evaluate_page_kind(
    *,
    responses: Sequence[VisionLabelResponse],
    proposal_id: str,
    page_idx: int,
    config: ConsensusConfig,
) -> tuple[ConsensusPageKind | None, list[DisagreementItem], list[float]]:
    total_models = len(responses)
    present = [(resp.model_id, resp.page_kind) for resp in responses if resp.page_kind is not None]
    if not present:
        return None, [], []

    kinds = [cand.kind for _, cand in present]
    confidences = [cand.confidence for _, cand in present]
    kind_counts = Counter(kinds)
    top_kind: PageKind = max(
        kind_counts,
        key=lambda kind: (kind_counts[kind], str(kind)),
    )
    coverage = len(present) / total_models
    kind_agreement = kind_counts[top_kind] / len(present)
    mean_conf = sum(confidences) / len(confidences)
    agreement_score = coverage * kind_agreement

    reason = classify_page_kind_disagreement(
        present_count=len(present),
        total_models=total_models,
        kind_agreement=kind_agreement,
        mean_confidence=mean_conf,
        config=config,
    )
    if reason is not None or agreement_score < config.agreement_threshold:
        effective_reason = reason if reason is not None else "label_conflict"
        candidates = [
            ModelCandidateOutput(
                model_id=model_id,
                page_kind=cand.kind,
                confidence=cand.confidence,
            )
            for model_id, cand in present
        ]
        item = build_disagreement_item(
            proposal_id=proposal_id,
            page_idx=page_idx,
            target_kind="page_kind",
            index=0,
            reason=effective_reason,
            agreement_score=agreement_score,
            bbox=None,
            candidates=candidates,
            detail=(
                f"coverage={len(present)}/{total_models}, "
                f"kind_agreement={kind_agreement:.2f}, conf={mean_conf:.2f}"
            ),
        )
        return None, [item], [agreement_score]

    consensus = ConsensusPageKind(
        kind=top_kind,
        confidence=mean_conf,
        agreement_score=agreement_score,
        supporting_models=tuple(model_id for model_id, _ in present),
    )
    return consensus, [], [agreement_score]


def _single_model_result(
    *,
    response: VisionLabelResponse,
    proposal_id: str,
) -> PageConsensusResult:
    candidates = (
        ModelCandidateOutput(
            model_id=response.model_id,
            page_kind=response.page_kind.kind if response.page_kind is not None else None,
            confidence=response.page_kind.confidence if response.page_kind is not None else 0.0,
        ),
    )
    disagreement = build_disagreement_item(
        proposal_id=proposal_id,
        page_idx=response.page_idx,
        target_kind="page",
        index=0,
        reason="single_model_only",
        agreement_score=0.0,
        bbox=None,
        candidates=candidates,
        detail="Auto-apply requires at least 2 distinct models.",
    )
    words = tuple(
        ConsensusWord(
            text=word.text,
            bbox=word.bbox,
            confidence=word.confidence,
            agreement_score=0.0,
            supporting_models=(response.model_id,),
        )
        for word in response.words
    )
    regions = tuple(
        ConsensusRegion(
            role=region.role,
            bbox=region.bbox,
            confidence=region.confidence,
            agreement_score=0.0,
            supporting_models=(response.model_id,),
            text=region.text,
        )
        for region in response.regions
    )
    page_kind = (
        ConsensusPageKind(
            kind=response.page_kind.kind,
            confidence=response.page_kind.confidence,
            agreement_score=0.0,
            supporting_models=(response.model_id,),
        )
        if response.page_kind is not None
        else None
    )
    return PageConsensusResult(
        proposal_id=proposal_id,
        page_idx=response.page_idx,
        model_ids=(response.model_id,),
        status="needs_review",
        can_auto_apply=False,
        agreement_score=0.0,
        words=words,
        regions=regions,
        page_kind=page_kind,
        disagreements=(disagreement,),
    )


def compute_page_consensus(
    responses: Sequence[VisionLabelResponse],
    *,
    config: ConsensusConfig | None = None,
    proposal_id: str | None = None,
) -> PageConsensusResult:
    """Compute multi-model consensus and disagreement items for a single page."""
    if not responses:
        msg = "compute_page_consensus requires at least one VisionLabelResponse"
        raise ValueError(msg)

    effective_config = config if config is not None else ConsensusConfig()
    page_idx = responses[0].page_idx
    seen_models: set[str] = set()
    for resp in responses:
        if resp.page_idx != page_idx:
            msg = f"Mismatched page_idx in consensus batch: expected {page_idx}, got {resp.page_idx}"
            raise ValueError(msg)
        if resp.model_id in seen_models:
            msg = f"Duplicate model_id in consensus batch: {resp.model_id}"
            raise ValueError(msg)
        seen_models.add(resp.model_id)

    model_ids = tuple(resp.model_id for resp in responses)
    resolved_proposal_id = (
        proposal_id if proposal_id is not None else _default_proposal_id(page_idx, model_ids)
    )

    required_quorum = max(_AUTO_APPLY_MIN_MODELS, effective_config.min_models)
    if len(responses) < required_quorum:
        if len(responses) == 1:
            return _single_model_result(
                response=responses[0],
                proposal_id=resolved_proposal_id,
            )
        candidates = tuple(
            ModelCandidateOutput(
                model_id=resp.model_id,
                page_kind=resp.page_kind.kind if resp.page_kind is not None else None,
                confidence=resp.page_kind.confidence if resp.page_kind is not None else 0.0,
            )
            for resp in responses
        )
        disagreement = build_disagreement_item(
            proposal_id=resolved_proposal_id,
            page_idx=page_idx,
            target_kind="page",
            index=0,
            reason="single_model_only",
            agreement_score=0.0,
            bbox=None,
            candidates=candidates,
            detail=f"Auto-apply requires at least {required_quorum} distinct models.",
        )
        return PageConsensusResult(
            proposal_id=resolved_proposal_id,
            page_idx=page_idx,
            model_ids=model_ids,
            status="needs_review",
            can_auto_apply=False,
            agreement_score=0.0,
            disagreements=(disagreement,),
        )

    words, word_disagreements, word_scores = _evaluate_words(
        responses=responses,
        proposal_id=resolved_proposal_id,
        page_idx=page_idx,
        config=effective_config,
    )
    regions, region_disagreements, region_scores = _evaluate_regions(
        responses=responses,
        proposal_id=resolved_proposal_id,
        page_idx=page_idx,
        config=effective_config,
    )
    page_kind, pk_disagreements, pk_scores = _evaluate_page_kind(
        responses=responses,
        proposal_id=resolved_proposal_id,
        page_idx=page_idx,
        config=effective_config,
    )

    all_disagreements = tuple(word_disagreements + region_disagreements + pk_disagreements)
    all_scores = word_scores + region_scores + pk_scores
    overall_score = sum(all_scores) / len(all_scores) if all_scores else 1.0

    can_auto_apply = len(all_disagreements) == 0 and overall_score >= effective_config.agreement_threshold
    status: ProposalStatus = "proposed" if can_auto_apply else "disagreed"

    return PageConsensusResult(
        proposal_id=resolved_proposal_id,
        page_idx=page_idx,
        model_ids=model_ids,
        status=status,
        can_auto_apply=can_auto_apply,
        agreement_score=overall_score,
        words=words,
        regions=regions,
        page_kind=page_kind,
        disagreements=all_disagreements,
    )
