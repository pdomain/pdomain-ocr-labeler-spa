"""Unit tests covering every disagreement reason code and summary helper."""

from __future__ import annotations

from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    NormalizedBBox,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionRegionCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.core.autolabel import (
    ConsensusConfig,
    compute_page_consensus,
    summarize_disagreements,
)


def test_text_mismatch_disagreement() -> None:
    bbox = NormalizedBBox(0.1, 0.1, 0.3, 0.15)
    resp_a = VisionLabelResponse(
        model_id="m1",
        page_idx=2,
        words=(VisionWordCandidate("Chapter", bbox, 0.95),),
    )
    resp_b = VisionLabelResponse(
        model_id="m2",
        page_idx=2,
        words=(VisionWordCandidate("Appendix", bbox, 0.94),),
    )

    result = compute_page_consensus([resp_a, resp_b], proposal_id="prop-text")

    assert result.can_auto_apply is False
    assert result.status == "disagreed"
    assert result.words == ()
    assert len(result.disagreements) == 1
    item = result.disagreements[0]
    assert item.reason == "text_mismatch"
    assert item.target_kind == "word"
    assert item.page_idx == 2
    assert item.proposal_id == "prop-text"
    assert [c.text for c in item.candidates] == ["Chapter", "Appendix"]


def test_bbox_shift_disagreement() -> None:
    # IoU is ~0.54: above word_iou_threshold (0.5) so they cluster,
    # but below bbox_shift_iou_threshold (0.7) so bbox_shift triggers.
    resp_a = VisionLabelResponse(
        model_id="m1",
        page_idx=0,
        words=(VisionWordCandidate("Title", NormalizedBBox(0.10, 0.10, 0.30, 0.20), 0.95),),
    )
    resp_b = VisionLabelResponse(
        model_id="m2",
        page_idx=0,
        words=(VisionWordCandidate("Title", NormalizedBBox(0.16, 0.10, 0.36, 0.20), 0.95),),
    )

    result = compute_page_consensus([resp_a, resp_b])

    assert result.can_auto_apply is False
    assert result.status == "disagreed"
    assert len(result.disagreements) == 1
    assert result.disagreements[0].reason == "bbox_shift"


def test_label_conflict_for_region_and_page_kind() -> None:
    bbox = NormalizedBBox(0.05, 0.05, 0.95, 0.20)
    resp_a = VisionLabelResponse(
        model_id="m1",
        page_idx=1,
        regions=(VisionRegionCandidate(RegionRole.PAGE_HEADER, bbox, 0.90),),
        page_kind=VisionPageKindCandidate(PageKind.BODY, 0.92),
    )
    resp_b = VisionLabelResponse(
        model_id="m2",
        page_idx=1,
        regions=(VisionRegionCandidate(RegionRole.TITLE, bbox, 0.88),),
        page_kind=VisionPageKindCandidate(PageKind.TITLE_PAGE, 0.91),
    )

    result = compute_page_consensus([resp_a, resp_b])

    assert result.can_auto_apply is False
    assert result.status == "disagreed"
    assert result.regions == ()
    assert result.page_kind is None
    reasons = {(d.target_kind, d.reason) for d in result.disagreements}
    assert reasons == {("region", "label_conflict"), ("page_kind", "label_conflict")}
    assert summarize_disagreements(result.disagreements) == {"label_conflict": 2}


def test_missing_detection_disagreement() -> None:
    bbox = NormalizedBBox(0.2, 0.3, 0.4, 0.35)
    resp_a = VisionLabelResponse(
        model_id="m1",
        page_idx=0,
        words=(VisionWordCandidate("OnlyOne", bbox, 0.92),),
        page_kind=VisionPageKindCandidate(PageKind.BODY, 0.95),
    )
    resp_b = VisionLabelResponse(
        model_id="m2",
        page_idx=0,
        words=(),
        page_kind=None,
    )

    result = compute_page_consensus([resp_a, resp_b])

    assert result.can_auto_apply is False
    assert result.status == "disagreed"
    assert summarize_disagreements(result.disagreements) == {"missing_detection": 2}


def test_low_confidence_disagreement() -> None:
    bbox = NormalizedBBox(0.1, 0.1, 0.3, 0.15)
    resp_a = VisionLabelResponse(
        model_id="m1",
        page_idx=0,
        words=(VisionWordCandidate("faint", bbox, 0.30),),
    )
    resp_b = VisionLabelResponse(
        model_id="m2",
        page_idx=0,
        words=(VisionWordCandidate("faint", bbox, 0.35),),
    )

    result = compute_page_consensus([resp_a, resp_b], config=ConsensusConfig(min_confidence=0.5))

    assert result.can_auto_apply is False
    assert result.status == "disagreed"
    assert len(result.disagreements) == 1
    assert result.disagreements[0].reason == "low_confidence"
