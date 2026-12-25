"""Protocol and edge data types for vision-LLM adapters.

``core/autolabel/`` depends only on these frozen types and
``IVisionModelRunner``; it never imports HTTP clients or provider SDKs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from pdomain_book_contracts.annotation import PageKind, RegionRole


@dataclass(frozen=True, slots=True)
class NormalizedBBox:
    """Axis-aligned bounding box in normalized ``[0.0, 1.0]`` page coordinates."""

    x0: float
    y0: float
    x1: float
    y1: float


@dataclass(frozen=True, slots=True)
class BookContextSummary:
    """Compact cross-page book structure passed to vision models in Pass 2."""

    running_headers: tuple[str, ...] = ()
    running_footers: tuple[str, ...] = ()
    page_number_pattern: str = ""
    chapter_headings: tuple[str, ...] = ()
    recurring_patterns: tuple[str, ...] = ()
    notes: str = ""


@dataclass(frozen=True, slots=True)
class VisionTaskFlags:
    """Which labeling tasks a vision-LLM runner should perform on a page."""

    ocr: bool = True
    layout: bool = True
    page_kind: bool = True


@dataclass(frozen=True, slots=True)
class VisionLabelRequest:
    """Single-page labeling request sent to an ``IVisionModelRunner``."""

    image_bytes: bytes
    image_width: int
    image_height: int
    mime_type: str = "image/png"
    page_idx: int = 0
    book_context: BookContextSummary | None = None
    tasks: VisionTaskFlags = field(default_factory=VisionTaskFlags)


@dataclass(frozen=True, slots=True)
class VisionWordCandidate:
    """Clamped OCR word candidate emitted at the adapter edge."""

    text: str
    bbox: NormalizedBBox
    confidence: float


@dataclass(frozen=True, slots=True)
class VisionRegionCandidate:
    """Clamped layout region candidate emitted at the adapter edge."""

    role: RegionRole
    bbox: NormalizedBBox
    confidence: float
    text: str = ""


@dataclass(frozen=True, slots=True)
class VisionPageKindCandidate:
    """Validated page-kind prediction emitted at the adapter edge."""

    kind: PageKind
    confidence: float


@dataclass(frozen=True, slots=True)
class VisionParseWarnings:
    """Counts of untrusted-output anomalies normalized at the adapter edge."""

    dropped_degenerate_boxes: int = 0
    clamped_boxes: int = 0
    rejected_labels: int = 0
    truncated_strings: int = 0
    malformed_items: int = 0


@dataclass(frozen=True, slots=True)
class VisionLabelResponse:
    """Validated, geometry-clamped labeling response from one vision model."""

    model_id: str
    page_idx: int
    words: tuple[VisionWordCandidate, ...] = ()
    regions: tuple[VisionRegionCandidate, ...] = ()
    page_kind: VisionPageKindCandidate | None = None
    warnings: VisionParseWarnings = field(default_factory=VisionParseWarnings)
    raw_text: str = ""


@dataclass(frozen=True, slots=True)
class AdapterHealth:
    """Non-mutating reachability and model availability status."""

    model_id: str
    healthy: bool
    detail: str = ""


@runtime_checkable
class IVisionModelRunner(Protocol):
    """Narrow protocol implemented structurally by all vision-LLM adapters."""

    @property
    def model_id(self) -> str:
        """Canonical ``<provider>:<model>`` identifier."""
        ...

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        """Run vision-LLM labeling on a single page image."""
        ...

    async def health_check(self) -> AdapterHealth:
        """Verify endpoint reachability and model availability without mutating state."""
        ...
