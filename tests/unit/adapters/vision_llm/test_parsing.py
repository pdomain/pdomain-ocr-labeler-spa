"""Unit tests for vision-LLM adapter-edge parsing and clamping."""

from __future__ import annotations

import json

import pytest
from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.parsing import (
    MAX_REGION_TEXT_LEN,
    MAX_WORD_TEXT_LEN,
    VisionParseError,
    clamp_bbox,
    clamp_confidence,
    parse_page_kind,
    parse_region_role,
    parse_vision_label_response,
)


def test_parse_malformed_json_raises() -> None:
    with pytest.raises(VisionParseError, match="Malformed JSON"):
        _ = parse_vision_label_response("{not valid json", model_id="ollama:qwen2.5vl:7b", page_idx=0)


def test_parse_non_object_json_raises() -> None:
    with pytest.raises(VisionParseError, match="Expected JSON object"):
        _ = parse_vision_label_response("[1, 2, 3]", model_id="ollama:qwen2.5vl:7b", page_idx=0)


def test_parse_code_fenced_json_succeeds() -> None:
    raw = """```json
    {
      "page_kind": {"kind": "chapter_opening", "confidence": 0.92},
      "words": [{"text": "CHAPTER", "bbox": [0.1, 0.2, 0.4, 0.25], "confidence": 0.95}],
      "regions": [
        {
          "role": "page-header",
          "bbox": {"x0": 0.1, "y0": 0.02, "x1": 0.9, "y1": 0.06},
          "confidence": 0.88,
          "text": "Header"
        }
      ]
    }
    ```"""
    resp = parse_vision_label_response(raw, model_id="ollama:qwen2.5vl:7b", page_idx=3)
    assert resp.model_id == "ollama:qwen2.5vl:7b"
    assert resp.page_idx == 3
    assert resp.page_kind is not None
    assert resp.page_kind.kind == PageKind.CHAPTER_OPENING
    assert resp.page_kind.confidence == pytest.approx(0.92)
    assert len(resp.words) == 1
    assert resp.words[0].text == "CHAPTER"
    assert len(resp.regions) == 1
    assert resp.regions[0].role == RegionRole.PAGE_HEADER
    assert resp.regions[0].text == "Header"
    assert resp.warnings.dropped_degenerate_boxes == 0
    assert resp.warnings.clamped_boxes == 0
    assert resp.warnings.rejected_labels == 0


def test_clamp_bbox_out_of_bounds_and_degenerate() -> None:
    bbox, clamped, degenerate = clamp_bbox([-0.2, 0.1, 1.4, 0.9])
    assert bbox is not None
    assert (bbox.x0, bbox.y0, bbox.x1, bbox.y1) == (0.0, 0.1, 1.0, 0.9)
    assert clamped is True
    assert degenerate is False

    # Degenerate after clamping (both x0 and x1 < 0)
    bbox2, clamped2, degenerate2 = clamp_bbox([-0.5, 0.1, -0.1, 0.2])
    assert bbox2 is None
    assert clamped2 is True
    assert degenerate2 is True

    # Inverted coordinates
    bbox3, _, degenerate3 = clamp_bbox([0.5, 0.2, 0.4, 0.8])
    assert bbox3 is None
    assert degenerate3 is True

    # Non-finite / bool / wrong length
    for bad in ([float("nan"), 0.0, 0.5, 0.5], [True, 0.0, 0.5, 0.5], [0.1, 0.2, 0.3], "invalid"):
        b, _, deg = clamp_bbox(bad)
        assert b is None
        assert deg is True


def test_clamp_confidence_bounds() -> None:
    assert clamp_confidence(-0.5) == 0.0
    assert clamp_confidence(1.7) == 1.0
    assert clamp_confidence(0.42) == pytest.approx(0.42)
    assert clamp_confidence(float("inf"), default=0.25) == pytest.approx(0.25)
    assert clamp_confidence(True, default=0.1) == pytest.approx(0.1)
    assert clamp_confidence("high", default=0.0) == 0.0


def test_unknown_labels_rejected_and_counted() -> None:
    raw = json.dumps(
        {
            "page_kind": {"kind": "made_up_kind", "confidence": 0.9},
            "regions": [
                {"role": "not_a_real_role", "bbox": [0.1, 0.1, 0.5, 0.5], "confidence": 0.8},
                {"role": "paragraph", "bbox": [0.1, 0.2, 0.8, 0.4], "confidence": 0.9},
            ],
        }
    )
    resp = parse_vision_label_response(raw, model_id="vllm:internvl2.5-8b", page_idx=1)
    assert resp.page_kind is None
    assert len(resp.regions) == 1
    assert resp.regions[0].role == RegionRole.PARAGRAPH
    assert resp.warnings.rejected_labels == 2


def test_runaway_strings_truncated_and_degenerate_boxes_dropped() -> None:
    raw = json.dumps(
        {
            "words": [
                {"text": "a" * (MAX_WORD_TEXT_LEN + 50), "bbox": [-0.1, 0.1, 1.2, 0.2], "confidence": 1.5},
                {"text": "dropme", "bbox": [0.5, 0.5, 0.5, 0.6], "confidence": 0.9},
                "not-a-dict",
            ],
            "regions": [
                {
                    "role": "footnote",
                    "bbox": [0.1, 0.8, 0.9, 0.95],
                    "confidence": -0.2,
                    "text": "b" * (MAX_REGION_TEXT_LEN + 20),
                },
                {"role": "footnote", "bbox": [0.9, 0.8, 0.1, 0.95], "confidence": 0.5},
            ],
        }
    )
    resp = parse_vision_label_response(raw, model_id="ollama:qwen2.5vl:7b", page_idx=2)
    assert len(resp.words) == 1
    assert len(resp.words[0].text) == MAX_WORD_TEXT_LEN
    assert resp.words[0].confidence == 1.0
    assert resp.words[0].bbox.x0 == 0.0
    assert resp.words[0].bbox.x1 == 1.0
    assert len(resp.regions) == 1
    assert len(resp.regions[0].text) == MAX_REGION_TEXT_LEN
    assert resp.regions[0].confidence == 0.0
    assert resp.warnings.clamped_boxes == 1
    assert resp.warnings.dropped_degenerate_boxes == 2
    assert resp.warnings.truncated_strings == 2
    assert resp.warnings.malformed_items == 1


def test_label_parsers_cover_canonical_enums() -> None:
    assert parse_page_kind("BODY") == PageKind.BODY
    assert parse_page_kind("title_page") == PageKind.TITLE_PAGE
    assert parse_page_kind("unknown_thing") is None
    assert parse_page_kind(123) is None

    assert parse_region_role("Page Footer") == RegionRole.PAGE_FOOTER
    assert parse_region_role("decorated_initial") == RegionRole.DECORATED_INITIAL
    assert parse_region_role("nonexistent") is None
    assert parse_region_role(None) is None
