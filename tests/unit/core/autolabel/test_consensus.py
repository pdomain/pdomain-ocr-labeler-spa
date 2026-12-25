"""Unit tests for the pure 2+ model consensus engine in core/autolabel/."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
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
    compute_iou,
    compute_page_consensus,
    merge_bboxes,
    normalized_edit_similarity,
)

_FORBIDDEN_NETWORK_MODULES = frozenset(
    {
        "aiohttp",
        "anthropic",
        "http",
        "httpx",
        "httpx2",
        "openai",
        "requests",
        "socket",
        "urllib",
        "urllib3",
    }
)


def _make_response(
    model_id: str,
    *,
    page_idx: int = 0,
    words: tuple[VisionWordCandidate, ...] = (),
    regions: tuple[VisionRegionCandidate, ...] = (),
    page_kind: VisionPageKindCandidate | None = None,
) -> VisionLabelResponse:
    return VisionLabelResponse(
        model_id=model_id,
        page_idx=page_idx,
        words=words,
        regions=regions,
        page_kind=page_kind,
    )


def test_core_autolabel_has_zero_network_imports() -> None:
    """Assert core/autolabel/ stays pure with zero network or adapter-client imports."""
    package_dir = (
        Path(__file__).resolve().parents[4] / "src" / "pdomain_ocr_labeler_spa" / "core" / "autolabel"
    )
    py_files = sorted(package_dir.glob("*.py"))
    assert py_files, f"Expected Python files under {package_dir}"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_level = alias.name.split(".")[0]
                    assert top_level not in _FORBIDDEN_NETWORK_MODULES, (
                        f"{py_file.name} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                top_level = node.module.split(".")[0]
                assert top_level not in _FORBIDDEN_NETWORK_MODULES, (
                    f"{py_file.name} imports from forbidden module {node.module}"
                )
                assert not node.module.endswith((".openai_compat", ".cloud", ".registry")), (
                    f"{py_file.name} must not import network adapter {node.module}"
                )


def test_compute_iou_and_merge_bboxes() -> None:
    box_a = NormalizedBBox(0.1, 0.2, 0.5, 0.6)
    box_b = NormalizedBBox(0.1, 0.2, 0.5, 0.6)
    disjoint = NormalizedBBox(0.6, 0.6, 0.9, 0.9)

    assert compute_iou(box_a, box_b) == pytest.approx(1.0)
    assert compute_iou(box_a, disjoint) == pytest.approx(0.0)

    merged = merge_bboxes([NormalizedBBox(0.1, 0.2, 0.5, 0.6), NormalizedBBox(0.2, 0.2, 0.6, 0.6)])
    assert merged == NormalizedBBox(0.15000000000000002, 0.2, 0.55, 0.6)

    with pytest.raises(ValueError, match="at least one"):
        _ = merge_bboxes([])


def test_normalized_edit_similarity() -> None:
    assert normalized_edit_similarity("", "") == 1.0
    assert normalized_edit_similarity("Chapter", "Chapter") == 1.0
    assert normalized_edit_similarity("Chapter", "Chaptr") == pytest.approx(6 / 7)
    assert normalized_edit_similarity("abc", "xyz") == pytest.approx(0.0)


def test_two_model_full_agreement_enables_auto_apply() -> None:
    bbox_word = NormalizedBBox(0.1, 0.1, 0.3, 0.15)
    bbox_region = NormalizedBBox(0.05, 0.05, 0.95, 0.9)
    resp_a = _make_response(
        "ollama:qwen2.5vl:7b",
        words=(VisionWordCandidate("Chapter", bbox_word, 0.95),),
        regions=(VisionRegionCandidate(RegionRole.TITLE, bbox_region, 0.92, "Chapter"),),
        page_kind=VisionPageKindCandidate(PageKind.CHAPTER_OPENING, 0.94),
    )
    resp_b = _make_response(
        "vllm:internvl2.5-8b",
        words=(VisionWordCandidate("Chapter", NormalizedBBox(0.105, 0.1, 0.305, 0.15), 0.91),),
        regions=(
            VisionRegionCandidate(
                RegionRole.TITLE,
                NormalizedBBox(0.05, 0.055, 0.95, 0.9),
                0.89,
                "Chapter",
            ),
        ),
        page_kind=VisionPageKindCandidate(PageKind.CHAPTER_OPENING, 0.90),
    )

    result = compute_page_consensus([resp_a, resp_b], proposal_id="prop-1")

    assert result.proposal_id == "prop-1"
    assert result.status == "proposed"
    assert result.can_auto_apply is True
    assert result.disagreements == ()
    assert result.agreement_score == pytest.approx(1.0)
    assert len(result.words) == 1
    assert result.words[0].text == "Chapter"
    assert result.words[0].supporting_models == ("ollama:qwen2.5vl:7b", "vllm:internvl2.5-8b")
    assert len(result.regions) == 1
    assert result.regions[0].role is RegionRole.TITLE
    assert result.page_kind is not None
    assert result.page_kind.kind is PageKind.CHAPTER_OPENING


def test_three_model_consensus_with_minor_ocr_typo_within_threshold() -> None:
    bbox = NormalizedBBox(0.1, 0.2, 0.4, 0.25)
    responses = [
        _make_response("m1", words=(VisionWordCandidate("illustrations", bbox, 0.95),)),
        _make_response("m2", words=(VisionWordCandidate("illustrations", bbox, 0.92),)),
        _make_response("m3", words=(VisionWordCandidate("illustration", bbox, 0.88),)),
    ]

    result = compute_page_consensus(responses)

    assert result.can_auto_apply is True
    assert result.status == "proposed"
    assert len(result.words) == 1
    assert result.words[0].text == "illustrations"
    assert result.words[0].supporting_models == ("m1", "m2", "m3")


def test_single_model_never_auto_applies_even_when_min_models_is_one() -> None:
    bbox = NormalizedBBox(0.1, 0.1, 0.3, 0.15)
    resp = _make_response(
        "ollama:qwen2.5vl:7b",
        words=(VisionWordCandidate("Hello", bbox, 0.99),),
        page_kind=VisionPageKindCandidate(PageKind.BODY, 0.99),
    )

    result = compute_page_consensus([resp], config=ConsensusConfig(min_models=1))

    assert result.can_auto_apply is False
    assert result.status == "needs_review"
    assert len(result.disagreements) == 1
    assert result.disagreements[0].reason == "single_model_only"
    assert result.disagreements[0].target_kind == "page"
    assert len(result.words) == 1
    assert result.words[0].text == "Hello"


def test_validation_rejects_empty_duplicate_or_mismatched_page_idx() -> None:
    with pytest.raises(ValueError, match="at least one"):
        _ = compute_page_consensus([])

    resp_a = _make_response("m1", page_idx=0)
    with pytest.raises(ValueError, match="Duplicate model_id"):
        _ = compute_page_consensus([resp_a, _make_response("m1", page_idx=0)])

    with pytest.raises(ValueError, match="Mismatched page_idx"):
        _ = compute_page_consensus([resp_a, _make_response("m2", page_idx=1)])

    with pytest.raises(ValueError, match="within"):
        _ = ConsensusConfig(agreement_threshold=1.5)
