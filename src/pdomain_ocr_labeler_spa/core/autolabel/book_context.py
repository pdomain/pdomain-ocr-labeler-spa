"""Pure cross-page book context synthesizer for multi-model auto-labeling.

Implements the two-pass book-level structural aggregation described in the
autolabel plan:
1. Pass 1 extracts lightweight per-page structural signals (margin bands,
   page numbers, heading candidates, repeated boilerplate, decorative rules,
   drop caps, marginalia, and front/back-matter transitions).
2. Deterministic aggregation synthesizes a ``BookContextAnalysis`` and its
   compact ``BookContextSummary`` for Pass 2 context-conditioned labeling.

This module has zero network capability and performs no filesystem I/O.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import median
from typing import TYPE_CHECKING, Literal

from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    BookContextSummary,
    NormalizedBBox,
    VisionLabelResponse,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

PageParity = Literal["even", "odd", "all"]
NumeralStyle = Literal["arabic", "roman_lower", "roman_upper", "mixed", "none"]
PageNumberPosition = Literal[
    "top-left",
    "top-center",
    "top-right",
    "top-outer",
    "bottom-left",
    "bottom-center",
    "bottom-right",
    "bottom-outer",
    "mixed",
    "none",
]

_ARABIC_RE = re.compile(r"^[1-9]\d{0,3}$")
_ROMAN_VALID_RE = re.compile(
    r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$",
    re.IGNORECASE,
)
_CHAPTER_HEADING_RE = re.compile(
    r"^(?:chapter|book|part|section|act|scene|canto|prologue|epilogue|introduction|preface|appendix)\b",
    re.IGNORECASE,
)
_EDGE_PAGE_NUM_PREFIX_RE = re.compile(r"^(?:[1-9]\d{0,3}|[ivxlcdm]{1,6})\s{1,}(?=\S)", re.IGNORECASE)
_EDGE_PAGE_NUM_SUFFIX_RE = re.compile(r"(?<=\S)\s{1,}(?:[1-9]\d{0,3}|[ivxlcdm]{1,6})$", re.IGNORECASE)
_RULE_TEXT_RE = re.compile(r"^[\s_\-=*~·•\u2013\u2014]{3,}$")
_WHITESPACE_RE = re.compile(r"\s+")

_FRONT_MATTER_KINDS = frozenset(
    {
        PageKind.TITLE_PAGE,
        PageKind.HALF_TITLE,
        PageKind.CONTENTS,
        PageKind.DEDICATION,
        PageKind.PREFACE,
    }
)
_BACK_MATTER_KINDS = frozenset(
    {
        PageKind.INDEX,
        PageKind.ERRATA,
        PageKind.ADVERTISEMENT,
        PageKind.COLOPHON,
    }
)
_HEADING_ROLES = frozenset({RegionRole.TITLE, RegionRole.SECTION})
_ROMAN_VALUES: dict[str, int] = {
    "I": 1,
    "V": 5,
    "X": 10,
    "L": 50,
    "C": 100,
    "D": 500,
    "M": 1000,
}


def _validate_unit_interval(name: str, value: float) -> None:
    if not 0.0 <= value <= 1.0:
        msg = f"{name} must be within [0.0, 1.0], got {value}"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class BookContextConfig:
    """Thresholds controlling cross-page book context synthesis."""

    top_band_max_y: float = 0.14
    bottom_band_min_y: float = 0.86
    left_margin_max_x: float = 0.18
    right_margin_min_x: float = 0.82
    min_recurring_pages: int = 2
    min_recurring_ratio: float = 0.25
    heading_min_height_ratio: float = 1.25
    max_summary_items: int = 12

    def __post_init__(self) -> None:
        _validate_unit_interval("top_band_max_y", self.top_band_max_y)
        _validate_unit_interval("bottom_band_min_y", self.bottom_band_min_y)
        _validate_unit_interval("left_margin_max_x", self.left_margin_max_x)
        _validate_unit_interval("right_margin_min_x", self.right_margin_min_x)
        _validate_unit_interval("min_recurring_ratio", self.min_recurring_ratio)
        if self.top_band_max_y >= self.bottom_band_min_y:
            msg = "top_band_max_y must be strictly less than bottom_band_min_y"
            raise ValueError(msg)
        if self.left_margin_max_x >= self.right_margin_min_x:
            msg = "left_margin_max_x must be strictly less than right_margin_min_x"
            raise ValueError(msg)
        if self.min_recurring_pages < 2:
            msg = f"min_recurring_pages must be >= 2, got {self.min_recurring_pages}"
            raise ValueError(msg)
        if self.heading_min_height_ratio <= 1.0:
            msg = f"heading_min_height_ratio must be > 1.0, got {self.heading_min_height_ratio}"
            raise ValueError(msg)
        if self.max_summary_items < 1:
            msg = f"max_summary_items must be >= 1, got {self.max_summary_items}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class TextSpanSignal:
    """Lightweight text and geometry signal extracted from one page element."""

    text: str
    bbox: NormalizedBBox
    role: RegionRole | None = None
    confidence: float = 1.0


@dataclass(frozen=True, slots=True)
class PageStructuralSignal:
    """Pass 1 structural summary for a single page."""

    page_idx: int
    spans: tuple[TextSpanSignal, ...] = ()
    page_kind: PageKind | None = None
    has_decorative_rule: bool = False
    has_drop_cap: bool = False


@dataclass(frozen=True, slots=True)
class RunningBandPattern:
    """Recurring running header or footer detected across pages."""

    text: str
    parity: PageParity
    y0: float
    y1: float
    page_count: int
    sample_pages: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PageNumberPattern:
    """Synthesized page-numbering convention across a book."""

    position: PageNumberPosition
    numeral_style: NumeralStyle
    monotonic_runs: tuple[tuple[int, int], ...]
    observed_count: int
    arabic_count: int
    roman_count: int


@dataclass(frozen=True, slots=True)
class ChapterHeadingEntry:
    """Detected chapter or major section heading on a specific page."""

    page_idx: int
    text: str
    y0: float
    y1: float


@dataclass(frozen=True, slots=True)
class BookContextAnalysis:
    """Full deterministic book-context analysis plus compact Pass 2 summary."""

    page_count: int
    running_headers: tuple[RunningBandPattern, ...]
    running_footers: tuple[RunningBandPattern, ...]
    page_numbers: PageNumberPattern
    chapter_headings: tuple[ChapterHeadingEntry, ...]
    recurring_patterns: tuple[str, ...]
    summary: BookContextSummary


@dataclass(frozen=True, slots=True)
class _PageNumObservation:
    page_idx: int
    value: int
    style: Literal["arabic", "roman_lower", "roman_upper"]
    vertical: Literal["top", "bottom"]
    horizontal: Literal["left", "center", "right"]


def _normalize_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip())


def parse_roman_numeral(token: str) -> int | None:
    """Parse a strict Roman numeral token into its integer value, or ``None``."""
    cleaned = token.strip()
    if not cleaned or not _ROMAN_VALID_RE.match(cleaned):
        return None
    upper = cleaned.upper()
    total = 0
    prev = 0
    for char in reversed(upper):
        val = _ROMAN_VALUES[char]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if total > 0 else None


def _classify_page_number_token(
    token: str,
) -> tuple[int, Literal["arabic", "roman_lower", "roman_upper"]] | None:
    cleaned = token.strip().strip("[]()-.")
    if not cleaned:
        return None
    if _ARABIC_RE.match(cleaned):
        return int(cleaned), "arabic"
    roman_val = parse_roman_numeral(cleaned)
    if roman_val is not None:
        if cleaned.islower():
            return roman_val, "roman_lower"
        if cleaned.isupper():
            return roman_val, "roman_upper"
    return None


def _strip_edge_page_number(text: str) -> str:
    cleaned = _normalize_text(text)
    if not cleaned:
        return ""
    stripped = _EDGE_PAGE_NUM_PREFIX_RE.sub("", cleaned)
    stripped = _EDGE_PAGE_NUM_SUFFIX_RE.sub("", stripped)
    return _normalize_text(stripped)


def _is_decorative_rule_span(span: TextSpanSignal) -> bool:
    if span.role is RegionRole.RULE:
        return True
    width = span.bbox.x1 - span.bbox.x0
    height = span.bbox.y1 - span.bbox.y0
    if width >= 0.25 and height <= 0.012 and (not span.text.strip() or _RULE_TEXT_RE.match(span.text)):
        return True
    return bool(_RULE_TEXT_RE.match(span.text.strip()))


def _is_drop_cap_span(span: TextSpanSignal, median_height: float) -> bool:
    if span.role is RegionRole.DECORATED_INITIAL:
        return True
    cleaned = span.text.strip()
    if len(cleaned) == 1 and cleaned.isupper() and cleaned.isalpha():
        height = span.bbox.y1 - span.bbox.y0
        if median_height > 0.0 and height >= median_height * 1.8:
            return True
    return False


def extract_page_signal(response: VisionLabelResponse) -> PageStructuralSignal:
    """Convert a Pass 1 ``VisionLabelResponse`` into a lightweight ``PageStructuralSignal``."""
    spans: list[TextSpanSignal] = [
        TextSpanSignal(
            text=region.text,
            bbox=region.bbox,
            role=region.role,
            confidence=region.confidence,
        )
        for region in response.regions
    ]
    if not spans:
        spans = [
            TextSpanSignal(
                text=word.text,
                bbox=word.bbox,
                role=None,
                confidence=word.confidence,
            )
            for word in response.words
        ]

    heights = [s.bbox.y1 - s.bbox.y0 for s in spans if s.text.strip() and (s.bbox.y1 - s.bbox.y0) > 0.0]
    median_height = median(heights) if heights else 0.0

    has_rule = any(_is_decorative_rule_span(s) for s in spans)
    has_drop_cap = any(_is_drop_cap_span(s, median_height) for s in spans)

    return PageStructuralSignal(
        page_idx=response.page_idx,
        spans=tuple(spans),
        page_kind=response.page_kind.kind if response.page_kind is not None else None,
        has_decorative_rule=has_rule,
        has_drop_cap=has_drop_cap,
    )


def _horizontal_zone(bbox: NormalizedBBox) -> Literal["left", "center", "right"]:
    cx = (bbox.x0 + bbox.x1) / 2.0
    if cx < 0.33:
        return "left"
    if cx > 0.67:
        return "right"
    return "center"


def _synthesize_running_band(
    pages: Sequence[PageStructuralSignal],
    *,
    is_header: bool,
    config: BookContextConfig,
) -> tuple[RunningBandPattern, ...]:
    target_role = RegionRole.PAGE_HEADER if is_header else RegionRole.PAGE_FOOTER
    # Map normalized_key -> parity -> list of (page_idx, display_text, y0, y1)
    by_text_parity: dict[str, dict[Literal["even", "odd"], list[tuple[int, str, float, float]]]] = (
        defaultdict(lambda: defaultdict(list))
    )

    for page in pages:
        parity: Literal["even", "odd"] = "even" if page.page_idx % 2 == 0 else "odd"
        seen_on_page: set[str] = set()
        for span in page.spans:
            in_band = (
                span.role is target_role
                or (is_header and span.bbox.y1 <= config.top_band_max_y)
                or (not is_header and span.bbox.y0 >= config.bottom_band_min_y)
            )
            if not in_band or span.role is RegionRole.PAGE_NUMBER:
                continue
            raw_text = _normalize_text(span.text)
            if not raw_text or _classify_page_number_token(raw_text) is not None:
                continue
            cleaned = _strip_edge_page_number(raw_text)
            if not cleaned or _classify_page_number_token(cleaned) is not None:
                continue
            key = cleaned.casefold()
            if key in seen_on_page:
                continue
            seen_on_page.add(key)
            by_text_parity[key][parity].append((page.page_idx, cleaned, span.bbox.y0, span.bbox.y1))

    even_total = sum(1 for p in pages if p.page_idx % 2 == 0)
    odd_total = sum(1 for p in pages if p.page_idx % 2 == 1)
    results: list[RunningBandPattern] = []

    for parity_map in by_text_parity.values():
        even_entries = parity_map.get("even", [])
        odd_entries = parity_map.get("odd", [])

        even_ok = len(even_entries) >= config.min_recurring_pages and (
            even_total == 0 or (len(even_entries) / even_total) >= config.min_recurring_ratio
        )
        odd_ok = len(odd_entries) >= config.min_recurring_pages and (
            odd_total == 0 or (len(odd_entries) / odd_total) >= config.min_recurring_ratio
        )

        if even_ok and odd_ok:
            combined = sorted(even_entries + odd_entries, key=lambda item: item[0])
            results.append(_build_running_pattern(combined, "all"))
        elif even_ok:
            results.append(_build_running_pattern(sorted(even_entries, key=lambda item: item[0]), "even"))
        elif odd_ok:
            results.append(_build_running_pattern(sorted(odd_entries, key=lambda item: item[0]), "odd"))
        else:
            combined = sorted(even_entries + odd_entries, key=lambda item: item[0])
            if len(combined) >= config.min_recurring_pages and (
                len(pages) == 0 or (len(combined) / len(pages)) >= config.min_recurring_ratio
            ):
                results.append(_build_running_pattern(combined, "all"))

    results.sort(key=lambda item: (-item.page_count, item.parity, item.text.casefold()))
    return tuple(results[: config.max_summary_items])


def _build_running_pattern(
    entries: Sequence[tuple[int, str, float, float]],
    parity: PageParity,
) -> RunningBandPattern:
    display_counts = Counter(item[1] for item in entries)
    canonical_text = sorted(display_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    mean_y0 = round(sum(item[2] for item in entries) / len(entries), 4)
    mean_y1 = round(sum(item[3] for item in entries) / len(entries), 4)
    sample_pages = tuple(item[0] for item in entries[:5])
    return RunningBandPattern(
        text=canonical_text,
        parity=parity,
        y0=mean_y0,
        y1=mean_y1,
        page_count=len(entries),
        sample_pages=sample_pages,
    )


def _synthesize_page_numbers(
    pages: Sequence[PageStructuralSignal],
    config: BookContextConfig,
) -> PageNumberPattern:
    observations: list[_PageNumObservation] = []

    for page in pages:
        best_obs: _PageNumObservation | None = None
        for span in page.spans:
            in_top = span.bbox.y1 <= config.top_band_max_y
            in_bottom = span.bbox.y0 >= config.bottom_band_min_y
            if not (in_top or in_bottom or span.role is RegionRole.PAGE_NUMBER):
                continue
            parsed = _classify_page_number_token(span.text)
            if parsed is None:
                continue
            val, style = parsed
            vertical: Literal["top", "bottom"] = "top" if (in_top or span.bbox.y1 < 0.5) else "bottom"
            horizontal = _horizontal_zone(span.bbox)
            candidate = _PageNumObservation(
                page_idx=page.page_idx,
                value=val,
                style=style,
                vertical=vertical,
                horizontal=horizontal,
            )
            if best_obs is None or span.role is RegionRole.PAGE_NUMBER:
                best_obs = candidate
                if span.role is RegionRole.PAGE_NUMBER:
                    break
        if best_obs is not None:
            observations.append(best_obs)

    if not observations:
        return PageNumberPattern(
            position="none",
            numeral_style="none",
            monotonic_runs=(),
            observed_count=0,
            arabic_count=0,
            roman_count=0,
        )

    arabic_count = sum(1 for o in observations if o.style == "arabic")
    roman_lower_count = sum(1 for o in observations if o.style == "roman_lower")
    roman_upper_count = sum(1 for o in observations if o.style == "roman_upper")
    roman_count = roman_lower_count + roman_upper_count

    styles_present = {o.style for o in observations}
    if len(styles_present) == 1:
        numeral_style: NumeralStyle = observations[0].style
    else:
        numeral_style = "mixed"

    position = _infer_page_number_position(observations)
    monotonic_runs = _find_monotonic_runs(observations)

    return PageNumberPattern(
        position=position,
        numeral_style=numeral_style,
        monotonic_runs=monotonic_runs,
        observed_count=len(observations),
        arabic_count=arabic_count,
        roman_count=roman_count,
    )


def _infer_page_number_position(observations: Sequence[_PageNumObservation]) -> PageNumberPosition:
    vertical_counts = Counter(o.vertical for o in observations)
    dominant_v, dominant_v_count = vertical_counts.most_common(1)[0]
    if dominant_v_count / len(observations) < 0.7:
        return "mixed"

    same_v = [o for o in observations if o.vertical == dominant_v]
    even_h = Counter(o.horizontal for o in same_v if o.page_idx % 2 == 0)
    odd_h = Counter(o.horizontal for o in same_v if o.page_idx % 2 == 1)

    if even_h and odd_h:
        top_even = even_h.most_common(1)[0][0]
        top_odd = odd_h.most_common(1)[0][0]
        if {top_even, top_odd} == {"left", "right"}:
            return "top-outer" if dominant_v == "top" else "bottom-outer"

    h_counts = Counter(o.horizontal for o in same_v)
    dominant_h, dominant_h_count = h_counts.most_common(1)[0]
    if dominant_h_count / len(same_v) < 0.7:
        return "mixed"

    if dominant_v == "top":
        if dominant_h == "left":
            return "top-left"
        if dominant_h == "center":
            return "top-center"
        return "top-right"
    if dominant_h == "left":
        return "bottom-left"
    if dominant_h == "center":
        return "bottom-center"
    return "bottom-right"


def _find_monotonic_runs(observations: Sequence[_PageNumObservation]) -> tuple[tuple[int, int], ...]:
    if not observations:
        return ()
    ordered = sorted(observations, key=lambda o: o.page_idx)
    runs: list[tuple[int, int]] = []
    run_start = ordered[0].page_idx
    prev = ordered[0]

    for curr in ordered[1:]:
        same_family = (curr.style == "arabic") == (prev.style == "arabic")
        if same_family and curr.value > prev.value:
            prev = curr
        else:
            if prev.page_idx > run_start:
                runs.append((run_start, prev.page_idx))
            run_start = curr.page_idx
            prev = curr

    if prev.page_idx > run_start:
        runs.append((run_start, prev.page_idx))
    return tuple(runs)


def _synthesize_chapter_headings(
    pages: Sequence[PageStructuralSignal],
    config: BookContextConfig,
) -> tuple[ChapterHeadingEntry, ...]:
    body_heights = [
        span.bbox.y1 - span.bbox.y0
        for page in pages
        for span in page.spans
        if span.bbox.y0 >= config.top_band_max_y
        and span.bbox.y1 <= config.bottom_band_min_y
        and span.text.strip()
        and (span.bbox.y1 - span.bbox.y0) > 0.0
    ]
    median_height = median(body_heights) if body_heights else 0.0

    headings: list[ChapterHeadingEntry] = []
    for page in pages:
        for span in page.spans:
            if span.bbox.y1 <= config.top_band_max_y or span.bbox.y0 >= config.bottom_band_min_y:
                continue
            text = _normalize_text(span.text)
            if not text or _classify_page_number_token(text) is not None:
                continue
            height = span.bbox.y1 - span.bbox.y0
            is_explicit_role = span.role in _HEADING_ROLES
            is_chapter_pattern = bool(_CHAPTER_HEADING_RE.match(text)) and len(text) <= 80
            is_tall_centered = (
                median_height > 0.0
                and height >= median_height * config.heading_min_height_ratio
                and _horizontal_zone(span.bbox) == "center"
                and span.bbox.y0 <= 0.45
                and len(text) <= 80
            )
            if is_explicit_role or is_chapter_pattern or is_tall_centered:
                headings.append(
                    ChapterHeadingEntry(
                        page_idx=page.page_idx,
                        text=text,
                        y0=round(span.bbox.y0, 4),
                        y1=round(span.bbox.y1, 4),
                    )
                )
                break

    return tuple(headings[: config.max_summary_items])


def _synthesize_recurring_patterns(
    pages: Sequence[PageStructuralSignal],
    page_numbers: PageNumberPattern,
    config: BookContextConfig,
) -> tuple[str, ...]:
    patterns: list[str] = []

    rule_pages = sum(1 for p in pages if p.has_decorative_rule)
    if rule_pages >= config.min_recurring_pages:
        patterns.append(f"decorative rules ({rule_pages}/{len(pages)} pages)")

    drop_cap_pages = sum(1 for p in pages if p.has_drop_cap)
    if drop_cap_pages >= config.min_recurring_pages:
        patterns.append(f"drop caps ({drop_cap_pages}/{len(pages)} pages)")

    left_margin_pages = 0
    right_margin_pages = 0
    for page in pages:
        has_left = any(
            (span.role is RegionRole.SIDENOTE or span.bbox.x1 <= config.left_margin_max_x)
            and span.bbox.y0 >= config.top_band_max_y
            and span.bbox.y1 <= config.bottom_band_min_y
            and span.bbox.x1 <= 0.5
            and bool(span.text.strip())
            for span in page.spans
        )
        has_right = any(
            (span.role is RegionRole.SIDENOTE or span.bbox.x0 >= config.right_margin_min_x)
            and span.bbox.y0 >= config.top_band_max_y
            and span.bbox.y1 <= config.bottom_band_min_y
            and span.bbox.x0 >= 0.5
            and bool(span.text.strip())
            for span in page.spans
        )
        if has_left:
            left_margin_pages += 1
        if has_right:
            right_margin_pages += 1

    if left_margin_pages >= config.min_recurring_pages and right_margin_pages >= config.min_recurring_pages:
        patterns.append(
            f"outer marginalia columns (left={left_margin_pages}, right={right_margin_pages} pages)"
        )
    elif left_margin_pages >= config.min_recurring_pages:
        patterns.append(f"left marginalia column ({left_margin_pages}/{len(pages)} pages)")
    elif right_margin_pages >= config.min_recurring_pages:
        patterns.append(f"right marginalia column ({right_margin_pages}/{len(pages)} pages)")

    front_pages = [p.page_idx for p in pages if p.page_kind in _FRONT_MATTER_KINDS]
    body_pages = [p.page_idx for p in pages if p.page_kind in {PageKind.BODY, PageKind.CHAPTER_OPENING}]
    back_pages = [p.page_idx for p in pages if p.page_kind in _BACK_MATTER_KINDS]

    if front_pages and body_pages and max(front_pages) < min(body_pages):
        patterns.append(f"front-matter to body transition after page {max(front_pages)}")
    elif page_numbers.roman_count > 0 and page_numbers.arabic_count > 0:
        patterns.append("front-matter roman numerals transitioning to arabic body numbering")

    if body_pages and back_pages and max(body_pages) < min(back_pages):
        patterns.append(f"body to back-matter transition at page {min(back_pages)}")

    return tuple(patterns[: config.max_summary_items])


def _format_page_number_summary(pattern: PageNumberPattern) -> str:
    if pattern.position == "none" or pattern.observed_count == 0:
        return ""
    run_part = ""
    if pattern.monotonic_runs:
        runs_text = ", ".join(f"p.{start}-{end}" for start, end in pattern.monotonic_runs[:3])
        run_part = f" (monotonic {runs_text})"
    return f"{pattern.position}, {pattern.numeral_style}{run_part}"


def synthesize_book_context(
    signals: Sequence[PageStructuralSignal],
    config: BookContextConfig | None = None,
) -> BookContextAnalysis:
    """Deterministically synthesize cross-page book context from Pass 1 page signals."""
    cfg = config if config is not None else BookContextConfig()
    ordered_pages = tuple(sorted(signals, key=lambda page: page.page_idx))

    if not ordered_pages:
        empty_numbers = PageNumberPattern(
            position="none",
            numeral_style="none",
            monotonic_runs=(),
            observed_count=0,
            arabic_count=0,
            roman_count=0,
        )
        return BookContextAnalysis(
            page_count=0,
            running_headers=(),
            running_footers=(),
            page_numbers=empty_numbers,
            chapter_headings=(),
            recurring_patterns=(),
            summary=BookContextSummary(notes="Synthesized from 0 pages"),
        )

    running_headers = _synthesize_running_band(ordered_pages, is_header=True, config=cfg)
    running_footers = _synthesize_running_band(ordered_pages, is_header=False, config=cfg)
    page_numbers = _synthesize_page_numbers(ordered_pages, config=cfg)
    chapter_headings = _synthesize_chapter_headings(ordered_pages, config=cfg)
    recurring_patterns = _synthesize_recurring_patterns(ordered_pages, page_numbers, config=cfg)

    summary = BookContextSummary(
        running_headers=tuple(f"{h.parity} (y={h.y0:.2f}-{h.y1:.2f}): {h.text}" for h in running_headers),
        running_footers=tuple(f"{f.parity} (y={f.y0:.2f}-{f.y1:.2f}): {f.text}" for f in running_footers),
        page_number_pattern=_format_page_number_summary(page_numbers),
        chapter_headings=tuple(f"p.{c.page_idx}: {c.text}" for c in chapter_headings),
        recurring_patterns=recurring_patterns,
        notes=f"Synthesized from {len(ordered_pages)} pages",
    )

    return BookContextAnalysis(
        page_count=len(ordered_pages),
        running_headers=running_headers,
        running_footers=running_footers,
        page_numbers=page_numbers,
        chapter_headings=chapter_headings,
        recurring_patterns=recurring_patterns,
        summary=summary,
    )


def synthesize_book_context_from_responses(
    responses: Sequence[VisionLabelResponse],
    config: BookContextConfig | None = None,
) -> BookContextAnalysis:
    """Convenience entry point: extract Pass 1 signals from model responses and synthesize context."""
    signals = tuple(extract_page_signal(response) for response in responses)
    return synthesize_book_context(signals, config=config)
