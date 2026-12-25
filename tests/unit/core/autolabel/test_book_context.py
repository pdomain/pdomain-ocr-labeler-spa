"""Unit tests for the pure cross-page book context synthesizer."""

from __future__ import annotations

import pytest
from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    BookContextSummary,
    NormalizedBBox,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionRegionCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.core.autolabel import (
    BookContextConfig,
    PageStructuralSignal,
    TextSpanSignal,
    extract_page_signal,
    parse_roman_numeral,
    synthesize_book_context,
    synthesize_book_context_from_responses,
)


def test_parse_roman_numeral_valid_and_invalid() -> None:
    assert parse_roman_numeral("i") == 1
    assert parse_roman_numeral("iv") == 4
    assert parse_roman_numeral("XII") == 12
    assert parse_roman_numeral("xliv") == 44
    assert parse_roman_numeral("") is None
    assert parse_roman_numeral("IIII") is None
    assert parse_roman_numeral("chapter") is None


def test_book_context_config_validation() -> None:
    with pytest.raises(ValueError, match="top_band_max_y must be strictly less"):
        _ = BookContextConfig(top_band_max_y=0.5, bottom_band_min_y=0.5)
    with pytest.raises(ValueError, match="min_recurring_pages"):
        _ = BookContextConfig(min_recurring_pages=1)
    with pytest.raises(ValueError, match="heading_min_height_ratio"):
        _ = BookContextConfig(heading_min_height_ratio=1.0)


def test_empty_book_returns_empty_summary() -> None:
    analysis = synthesize_book_context(())
    assert analysis.page_count == 0
    assert analysis.running_headers == ()
    assert analysis.running_footers == ()
    assert analysis.page_numbers.position == "none"
    assert analysis.page_numbers.numeral_style == "none"
    assert analysis.chapter_headings == ()
    assert analysis.recurring_patterns == ()
    assert isinstance(analysis.summary, BookContextSummary)
    assert analysis.summary.notes == "Synthesized from 0 pages"


def test_recto_verso_running_headers_and_footers() -> None:
    pages: list[PageStructuralSignal] = []
    for idx in range(6):
        is_even = idx % 2 == 0
        header_text = f"{idx + 10}  THE ODYSSEY" if is_even else f"BOOK ONE  {idx + 10}"
        pages.append(
            PageStructuralSignal(
                page_idx=idx,
                spans=(
                    TextSpanSignal(
                        text=header_text,
                        bbox=NormalizedBBox(0.1, 0.03, 0.9, 0.07),
                        role=RegionRole.PAGE_HEADER,
                    ),
                    TextSpanSignal(
                        text="STANDARD EDITION",
                        bbox=NormalizedBBox(0.3, 0.92, 0.7, 0.96),
                        role=RegionRole.PAGE_FOOTER,
                    ),
                    TextSpanSignal(
                        text="Main body text on this page.",
                        bbox=NormalizedBBox(0.15, 0.2, 0.85, 0.25),
                        role=RegionRole.PARAGRAPH,
                    ),
                ),
                page_kind=PageKind.BODY,
            )
        )

    analysis = synthesize_book_context(pages)
    assert len(analysis.running_headers) == 2
    by_parity = {h.parity: h for h in analysis.running_headers}
    assert by_parity["even"].text == "THE ODYSSEY"
    assert by_parity["even"].page_count == 3
    assert by_parity["even"].y0 == pytest.approx(0.03)
    assert by_parity["even"].y1 == pytest.approx(0.07)
    assert by_parity["odd"].text == "BOOK ONE"
    assert by_parity["odd"].page_count == 3

    assert len(analysis.running_footers) == 1
    assert analysis.running_footers[0].parity == "all"
    assert analysis.running_footers[0].text == "STANDARD EDITION"
    assert analysis.running_footers[0].page_count == 6
    assert any("even (y=0.03-0.07): THE ODYSSEY" in s for s in analysis.summary.running_headers)
    assert any("odd (y=0.03-0.07): BOOK ONE" in s for s in analysis.summary.running_headers)
    assert any("all (y=0.92-0.96): STANDARD EDITION" in s for s in analysis.summary.running_footers)


def test_page_numbers_top_outer_and_roman_to_arabic_transition() -> None:
    pages: list[PageStructuralSignal] = [
        # Front-matter Roman numerals (pages 0..2 -> i, ii, iii)
        PageStructuralSignal(
            page_idx=0,
            spans=(
                TextSpanSignal(
                    text="i",
                    bbox=NormalizedBBox(0.05, 0.03, 0.12, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.PREFACE,
        ),
        PageStructuralSignal(
            page_idx=1,
            spans=(
                TextSpanSignal(
                    text="ii",
                    bbox=NormalizedBBox(0.88, 0.03, 0.95, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.PREFACE,
        ),
        PageStructuralSignal(
            page_idx=2,
            spans=(
                TextSpanSignal(
                    text="iii",
                    bbox=NormalizedBBox(0.05, 0.03, 0.12, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.CONTENTS,
        ),
        # Body Arabic numerals (pages 3..6 -> 1, 2, 3, 4)
        PageStructuralSignal(
            page_idx=3,
            spans=(
                TextSpanSignal(
                    text="1",
                    bbox=NormalizedBBox(0.88, 0.03, 0.95, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.CHAPTER_OPENING,
        ),
        PageStructuralSignal(
            page_idx=4,
            spans=(
                TextSpanSignal(
                    text="2",
                    bbox=NormalizedBBox(0.05, 0.03, 0.12, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.BODY,
        ),
        PageStructuralSignal(
            page_idx=5,
            spans=(
                TextSpanSignal(
                    text="3",
                    bbox=NormalizedBBox(0.88, 0.03, 0.95, 0.06),
                    role=RegionRole.PAGE_NUMBER,
                ),
            ),
            page_kind=PageKind.BODY,
        ),
    ]

    analysis = synthesize_book_context(pages)
    assert analysis.page_numbers.position == "top-outer"
    assert analysis.page_numbers.numeral_style == "mixed"
    assert analysis.page_numbers.roman_count == 3
    assert analysis.page_numbers.arabic_count == 3
    assert analysis.page_numbers.monotonic_runs == ((0, 2), (3, 5))
    assert "top-outer" in analysis.summary.page_number_pattern
    assert any("front-matter to body transition after page 2" in p for p in analysis.recurring_patterns)


def test_chapter_headings_and_recurring_patterns_from_responses() -> None:
    responses: list[VisionLabelResponse] = [
        VisionLabelResponse(
            model_id="ollama:qwen2.5vl:7b",
            page_idx=0,
            regions=(
                VisionRegionCandidate(
                    role=RegionRole.TITLE,
                    bbox=NormalizedBBox(0.25, 0.18, 0.75, 0.25),
                    confidence=0.95,
                    text="CHAPTER I. THE VOYAGE",
                ),
                VisionRegionCandidate(
                    role=RegionRole.RULE,
                    bbox=NormalizedBBox(0.2, 0.26, 0.8, 0.265),
                    confidence=0.9,
                    text="",
                ),
                VisionRegionCandidate(
                    role=RegionRole.DECORATED_INITIAL,
                    bbox=NormalizedBBox(0.15, 0.28, 0.22, 0.36),
                    confidence=0.92,
                    text="T",
                ),
                VisionRegionCandidate(
                    role=RegionRole.SIDENOTE,
                    bbox=NormalizedBBox(0.84, 0.30, 0.97, 0.38),
                    confidence=0.88,
                    text="Note 1",
                ),
                VisionRegionCandidate(
                    role=RegionRole.PARAGRAPH,
                    bbox=NormalizedBBox(0.15, 0.38, 0.80, 0.42),
                    confidence=0.95,
                    text="he ship sailed at dawn.",
                ),
            ),
            page_kind=VisionPageKindCandidate(kind=PageKind.CHAPTER_OPENING, confidence=0.96),
        ),
        VisionLabelResponse(
            model_id="ollama:qwen2.5vl:7b",
            page_idx=1,
            regions=(
                VisionRegionCandidate(
                    role=RegionRole.PARAGRAPH,
                    bbox=NormalizedBBox(0.25, 0.20, 0.75, 0.24),
                    confidence=0.94,
                    text="CHAPTER II. THE ISLAND",
                ),
                VisionRegionCandidate(
                    role=RegionRole.RULE,
                    bbox=NormalizedBBox(0.2, 0.25, 0.8, 0.255),
                    confidence=0.9,
                    text="---",
                ),
                VisionRegionCandidate(
                    role=RegionRole.DECORATED_INITIAL,
                    bbox=NormalizedBBox(0.15, 0.28, 0.22, 0.36),
                    confidence=0.92,
                    text="A",
                ),
                VisionRegionCandidate(
                    role=RegionRole.SIDENOTE,
                    bbox=NormalizedBBox(0.84, 0.32, 0.97, 0.40),
                    confidence=0.88,
                    text="Note 2",
                ),
                VisionRegionCandidate(
                    role=RegionRole.PARAGRAPH,
                    bbox=NormalizedBBox(0.15, 0.38, 0.80, 0.42),
                    confidence=0.95,
                    text="fter three days they saw land.",
                ),
            ),
            page_kind=VisionPageKindCandidate(kind=PageKind.BODY, confidence=0.95),
        ),
        VisionLabelResponse(
            model_id="ollama:qwen2.5vl:7b",
            page_idx=2,
            regions=(
                VisionRegionCandidate(
                    role=RegionRole.PARAGRAPH,
                    bbox=NormalizedBBox(0.15, 0.20, 0.80, 0.24),
                    confidence=0.95,
                    text="Index entry alpha, 12",
                ),
            ),
            page_kind=VisionPageKindCandidate(kind=PageKind.INDEX, confidence=0.97),
        ),
    ]

    analysis = synthesize_book_context_from_responses(responses)
    assert [h.text for h in analysis.chapter_headings] == [
        "CHAPTER I. THE VOYAGE",
        "CHAPTER II. THE ISLAND",
    ]
    assert [h.page_idx for h in analysis.chapter_headings] == [0, 1]
    assert any("decorative rules (2/3 pages)" in p for p in analysis.recurring_patterns)
    assert any("drop caps (2/3 pages)" in p for p in analysis.recurring_patterns)
    assert any("right marginalia column (2/3 pages)" in p for p in analysis.recurring_patterns)
    assert any("body to back-matter transition at page 2" in p for p in analysis.recurring_patterns)


def test_extract_page_signal_falls_back_to_words_and_is_deterministic() -> None:
    response = VisionLabelResponse(
        model_id="ollama:qwen2.5vl:7b",
        page_idx=4,
        words=(
            VisionWordCandidate(
                text="42",
                bbox=NormalizedBBox(0.47, 0.91, 0.53, 0.95),
                confidence=0.99,
            ),
            VisionWordCandidate(
                text="Hello",
                bbox=NormalizedBBox(0.15, 0.20, 0.30, 0.24),
                confidence=0.98,
            ),
        ),
    )
    signal = extract_page_signal(response)
    assert signal.page_idx == 4
    assert len(signal.spans) == 2

    # Order of input signals must not affect deterministic output.
    second = PageStructuralSignal(
        page_idx=5,
        spans=(
            TextSpanSignal(
                text="43",
                bbox=NormalizedBBox(0.47, 0.91, 0.53, 0.95),
                role=None,
            ),
        ),
    )
    a = synthesize_book_context([second, signal])
    b = synthesize_book_context([signal, second])
    assert a == b
    assert a.page_numbers.position == "bottom-center"
    assert a.page_numbers.numeral_style == "arabic"
    assert a.page_numbers.monotonic_runs == ((4, 5),)
