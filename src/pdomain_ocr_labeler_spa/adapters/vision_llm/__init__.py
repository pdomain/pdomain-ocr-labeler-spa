"""Vision-LLM adapter package for multi-model OCR and layout auto-labeling."""

from __future__ import annotations

from pdomain_ocr_labeler_spa.adapters.vision_llm.cloud import (
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_ANTHROPIC_VERSION,
    DEFAULT_OPENAI_BASE_URL,
    AnthropicCloudConfig,
    AnthropicVisionRunner,
    MissingCredentialsError,
    OpenAICloudConfig,
    OpenAIVisionRunner,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.openai_compat import (
    OpenAICompatConfig,
    OpenAICompatVisionRunner,
    VisionAdapterError,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.parsing import (
    VisionParseError,
    clamp_bbox,
    clamp_confidence,
    parse_page_kind,
    parse_region_role,
    parse_vision_label_response,
    truncate_text,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    AdapterHealth,
    BookContextSummary,
    IVisionModelRunner,
    NormalizedBBox,
    VisionLabelRequest,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionParseWarnings,
    VisionRegionCandidate,
    VisionTaskFlags,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.registry import (
    UnknownVisionProviderError,
    build_vision_runner,
    build_vision_runners,
    parse_model_spec,
)

__all__ = [
    "DEFAULT_ANTHROPIC_BASE_URL",
    "DEFAULT_ANTHROPIC_VERSION",
    "DEFAULT_OPENAI_BASE_URL",
    "AdapterHealth",
    "AnthropicCloudConfig",
    "AnthropicVisionRunner",
    "BookContextSummary",
    "IVisionModelRunner",
    "MissingCredentialsError",
    "NormalizedBBox",
    "OpenAICloudConfig",
    "OpenAICompatConfig",
    "OpenAICompatVisionRunner",
    "OpenAIVisionRunner",
    "UnknownVisionProviderError",
    "VisionAdapterError",
    "VisionLabelRequest",
    "VisionLabelResponse",
    "VisionPageKindCandidate",
    "VisionParseError",
    "VisionParseWarnings",
    "VisionRegionCandidate",
    "VisionTaskFlags",
    "VisionWordCandidate",
    "build_vision_runner",
    "build_vision_runners",
    "clamp_bbox",
    "clamp_confidence",
    "parse_model_spec",
    "parse_page_kind",
    "parse_region_role",
    "parse_vision_label_response",
    "truncate_text",
]
