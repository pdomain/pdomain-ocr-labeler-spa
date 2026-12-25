"""Adapter-edge parser, clamping, and vocabulary validation for vision-LLM outputs.

All untrusted model output is parsed, schema-checked, geometry-clamped,
and validated against ``pdomain_book_contracts.annotation`` vocabularies
here before entering ``core/autolabel/``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import cast

from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    NormalizedBBox,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionParseWarnings,
    VisionRegionCandidate,
    VisionWordCandidate,
)

MAX_WORD_TEXT_LEN = 256
MAX_REGION_TEXT_LEN = 4096
MAX_RAW_TEXT_LEN = 65536

_PAGE_KIND_BY_NORM: dict[str, PageKind] = {k.value.lower().replace("_", " ").strip(): k for k in PageKind}
_REGION_ROLE_BY_NORM: dict[str, RegionRole] = {
    r.value.lower().replace("_", " ").strip(): r for r in RegionRole
}


class VisionParseError(ValueError):
    """Raised when raw vision-LLM output cannot be parsed as a JSON object."""


def _strip_code_fences(raw: str) -> str:
    text = raw.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) >= 2 and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    return text


def _as_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return f


def clamp_confidence(value: object, *, default: float = 0.0) -> float:
    """Normalize a confidence score into ``[0.0, 1.0]``."""
    parsed = _as_finite_float(value)
    if parsed is None:
        return default
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _as_str_mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return {k: v for k, v in cast("Mapping[object, object]", value).items() if isinstance(k, str)}


def _as_object_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return list(cast("list[object]", value))


def clamp_bbox(raw_bbox: object) -> tuple[NormalizedBBox | None, bool, bool]:
    """Clamp a raw bounding box into ``[0.0, 1.0]`` with ``x0 < x1`` and ``y0 < y1``.

    Returns ``(bbox_or_none, was_clamped, was_degenerate)``.
    """
    coords: tuple[object, object, object, object] | None = None
    mapping_bbox = _as_str_mapping(raw_bbox)
    if mapping_bbox is not None:
        if all(k in mapping_bbox for k in ("x0", "y0", "x1", "y1")):
            coords = (
                mapping_bbox["x0"],
                mapping_bbox["y0"],
                mapping_bbox["x1"],
                mapping_bbox["y1"],
            )
    elif (
        isinstance(raw_bbox, Sequence)
        and not isinstance(raw_bbox, (str, bytes, bytearray))
        and len(raw_bbox) == 4
    ):
        coords = (raw_bbox[0], raw_bbox[1], raw_bbox[2], raw_bbox[3])

    if coords is None:
        return None, False, True

    parsed = [_as_finite_float(c) for c in coords]
    if any(c is None for c in parsed):
        return None, False, True

    x0_raw, y0_raw, x1_raw, y1_raw = (
        parsed[0],
        parsed[1],
        parsed[2],
        parsed[3],
    )
    if x0_raw is None or y0_raw is None or x1_raw is None or y1_raw is None:
        return None, False, True

    x0 = min(1.0, max(0.0, x0_raw))
    y0 = min(1.0, max(0.0, y0_raw))
    x1 = min(1.0, max(0.0, x1_raw))
    y1 = min(1.0, max(0.0, y1_raw))
    was_clamped = (x0 != x0_raw) or (y0 != y0_raw) or (x1 != x1_raw) or (y1 != y1_raw)

    if x0 >= x1 or y0 >= y1:
        return None, was_clamped, True

    return NormalizedBBox(x0=x0, y0=y0, x1=x1, y1=y1), was_clamped, False


def truncate_text(text: str, max_len: int) -> tuple[str, bool]:
    """Truncate runaway strings to ``max_len`` characters."""
    if len(text) <= max_len:
        return text, False
    return text[:max_len], True


def parse_page_kind(label: object) -> PageKind | None:
    """Validate a raw page-kind label against canonical ``PageKind`` values."""
    if not isinstance(label, str):
        return None
    norm = " ".join(label.lower().replace("_", " ").replace("-", " ").split())
    return _PAGE_KIND_BY_NORM.get(norm)


def parse_region_role(label: object) -> RegionRole | None:
    """Validate a raw region label against canonical ``RegionRole`` values."""
    if not isinstance(label, str):
        return None
    norm = " ".join(label.lower().replace("_", " ").replace("-", " ").split())
    return _REGION_ROLE_BY_NORM.get(norm)


def parse_vision_label_response(
    raw_text: str,
    *,
    model_id: str,
    page_idx: int,
) -> VisionLabelResponse:
    """Parse raw JSON output from a vision model into a clamped ``VisionLabelResponse``."""
    cleaned = _strip_code_fences(raw_text)
    try:
        decoded = cast("object", json.loads(cleaned))
    except json.JSONDecodeError as exc:
        raise VisionParseError(f"Malformed JSON from {model_id}: {exc.msg}") from exc

    payload = _as_str_mapping(decoded)
    if payload is None:
        raise VisionParseError(f"Expected JSON object from {model_id}, got {type(decoded).__name__}")

    dropped_degenerate_boxes = 0
    clamped_boxes = 0
    rejected_labels = 0
    truncated_strings = 0
    malformed_items = 0

    words: list[VisionWordCandidate] = []
    raw_words = payload.get("words")
    word_list = _as_object_list(raw_words)
    if word_list is not None:
        for item in word_list:
            word_map = _as_str_mapping(item)
            if word_map is None:
                malformed_items += 1
                continue
            raw_word_text = word_map.get("text")
            if not isinstance(raw_word_text, str):
                malformed_items += 1
                continue
            bbox, was_clamped, was_degenerate = clamp_bbox(word_map.get("bbox"))
            if was_clamped:
                clamped_boxes += 1
            if was_degenerate or bbox is None:
                dropped_degenerate_boxes += 1
                continue
            word_text, was_truncated = truncate_text(raw_word_text, MAX_WORD_TEXT_LEN)
            if was_truncated:
                truncated_strings += 1
            confidence = clamp_confidence(word_map.get("confidence"), default=0.0)
            words.append(VisionWordCandidate(text=word_text, bbox=bbox, confidence=confidence))
    elif raw_words is not None:
        malformed_items += 1

    regions: list[VisionRegionCandidate] = []
    raw_regions = payload.get("regions")
    region_list = _as_object_list(raw_regions)
    if region_list is not None:
        for item in region_list:
            reg_map = _as_str_mapping(item)
            if reg_map is None:
                malformed_items += 1
                continue
            role = parse_region_role(reg_map.get("role") or reg_map.get("label"))
            if role is None:
                rejected_labels += 1
                continue
            bbox, was_clamped, was_degenerate = clamp_bbox(reg_map.get("bbox"))
            if was_clamped:
                clamped_boxes += 1
            if was_degenerate or bbox is None:
                dropped_degenerate_boxes += 1
                continue
            raw_region_text = reg_map.get("text", "")
            region_text = raw_region_text if isinstance(raw_region_text, str) else ""
            region_text, was_truncated = truncate_text(region_text, MAX_REGION_TEXT_LEN)
            if was_truncated:
                truncated_strings += 1
            confidence = clamp_confidence(reg_map.get("confidence"), default=0.0)
            regions.append(
                VisionRegionCandidate(
                    role=role,
                    bbox=bbox,
                    confidence=confidence,
                    text=region_text,
                )
            )
    elif raw_regions is not None:
        malformed_items += 1

    page_kind_candidate: VisionPageKindCandidate | None = None
    raw_page_kind = payload.get("page_kind")
    if isinstance(raw_page_kind, str):
        kind = parse_page_kind(raw_page_kind)
        if kind is None:
            rejected_labels += 1
        else:
            page_kind_candidate = VisionPageKindCandidate(kind=kind, confidence=1.0)
    else:
        pk_map = _as_str_mapping(raw_page_kind)
        if pk_map is not None:
            kind = parse_page_kind(pk_map.get("kind") or pk_map.get("label"))
            if kind is None:
                rejected_labels += 1
            else:
                confidence = clamp_confidence(pk_map.get("confidence"), default=0.0)
                page_kind_candidate = VisionPageKindCandidate(kind=kind, confidence=confidence)
        elif raw_page_kind is not None:
            malformed_items += 1

    bounded_raw, raw_truncated = truncate_text(raw_text, MAX_RAW_TEXT_LEN)
    if raw_truncated:
        truncated_strings += 1

    return VisionLabelResponse(
        model_id=model_id,
        page_idx=page_idx,
        words=tuple(words),
        regions=tuple(regions),
        page_kind=page_kind_candidate,
        warnings=VisionParseWarnings(
            dropped_degenerate_boxes=dropped_degenerate_boxes,
            clamped_boxes=clamped_boxes,
            rejected_labels=rejected_labels,
            truncated_strings=truncated_strings,
            malformed_items=malformed_items,
        ),
        raw_text=bounded_raw,
    )
