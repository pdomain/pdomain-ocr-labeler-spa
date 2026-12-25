"""Cloud vision-LLM adapters for Anthropic Messages API and OpenAI Chat API.

Both runners implement ``IVisionModelRunner`` structurally, parse and clamp
all untrusted model output through ``parse_vision_label_response``, and never
run unless explicitly selected in a job request.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast, final

import httpx

from pdomain_ocr_labeler_spa.adapters.vision_llm.openai_compat import VisionAdapterError
from pdomain_ocr_labeler_spa.adapters.vision_llm.parsing import (
    parse_vision_label_response,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    AdapterHealth,
    BookContextSummary,
    VisionLabelRequest,
    VisionLabelResponse,
)

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504, 529})
_MAX_RETRY_AFTER_S = 60.0
_SYSTEM_PROMPT = "You are a precise OCR and document layout labeling assistant. Respond only with valid JSON."


class MissingCredentialsError(VisionAdapterError):
    """Raised when a cloud vision-LLM adapter is configured without an API key."""


@dataclass(frozen=True, slots=True)
class AnthropicCloudConfig:
    """Configuration for the Anthropic Messages API vision-LLM adapter."""

    model_id: str
    model_name: str
    api_key: str
    base_url: str = DEFAULT_ANTHROPIC_BASE_URL
    anthropic_version: str = DEFAULT_ANTHROPIC_VERSION
    timeout_s: float = 120.0
    max_concurrency: int = 2
    max_retries: int = 2
    retry_base_delay_s: float = 0.5
    temperature: float = 0.0
    max_tokens: int = 4096


@dataclass(frozen=True, slots=True)
class OpenAICloudConfig:
    """Configuration for the OpenAI Chat Completions vision-LLM adapter."""

    model_id: str
    model_name: str
    api_key: str
    base_url: str = DEFAULT_OPENAI_BASE_URL
    timeout_s: float = 120.0
    max_concurrency: int = 2
    max_retries: int = 2
    retry_base_delay_s: float = 0.5
    temperature: float = 0.0
    max_tokens: int = 4096


def _build_cloud_prompt(request: VisionLabelRequest) -> str:
    tasks: list[str] = []
    if request.tasks.ocr:
        tasks.append("words (text, normalized bbox [x0,y0,x1,y1], confidence)")
    if request.tasks.layout:
        tasks.append("regions (role, normalized bbox [x0,y0,x1,y1], confidence, optional text)")
    if request.tasks.page_kind:
        tasks.append("page_kind ({kind, confidence})")

    lines = [
        f"Label page {request.page_idx} ({request.image_width}x{request.image_height}px).",
        f"Return a single JSON object containing: {', '.join(tasks) or 'page_kind'}.",
        "All bounding boxes must be normalized to [0.0, 1.0] as [x0, y0, x1, y1].",
    ]
    ctx: BookContextSummary | None = request.book_context
    if ctx is not None:
        if ctx.running_headers:
            lines.append(f"Book running headers: {', '.join(ctx.running_headers)}.")
        if ctx.running_footers:
            lines.append(f"Book running footers: {', '.join(ctx.running_footers)}.")
        if ctx.page_number_pattern:
            lines.append(f"Page number pattern: {ctx.page_number_pattern}.")
        if ctx.chapter_headings:
            lines.append(f"Known chapter headings: {', '.join(ctx.chapter_headings)}.")
        if ctx.recurring_patterns:
            lines.append(f"Recurring patterns: {', '.join(ctx.recurring_patterns)}.")
        if ctx.notes:
            lines.append(f"Notes: {ctx.notes}")
    return "\n".join(lines)


def _as_str_mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return {k: v for k, v in cast("Mapping[object, object]", value).items() if isinstance(k, str)}


def _compute_retry_delay_s(
    response: httpx.Response | None,
    *,
    attempt: int,
    base_delay_s: float,
) -> float:
    if base_delay_s <= 0.0:
        return 0.0
    if response is not None:
        retry_after = cast("object", response.headers.get("retry-after"))
        if isinstance(retry_after, str):
            try:
                parsed = float(retry_after.strip())
            except ValueError:
                parsed = -1.0
            if parsed >= 0.0:
                return min(parsed, _MAX_RETRY_AFTER_S)
    return base_delay_s * float(1 << attempt)


async def _post_with_retry(
    *,
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, object],
    model_id: str,
    timeout_s: float,
    max_retries: int,
    retry_base_delay_s: float,
) -> httpx.Response:
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            response = await client.post(
                url,
                json=body,
                headers=headers,
                timeout=timeout_s,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            if attempt < max_retries:
                delay = _compute_retry_delay_s(None, attempt=attempt, base_delay_s=retry_base_delay_s)
                await asyncio.sleep(delay)
                continue
            raise VisionAdapterError(
                f"{model_id}: request failed after {attempt + 1} attempts: {exc}"
            ) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            last_error = VisionAdapterError(f"{model_id}: HTTP {response.status_code}")
            if attempt < max_retries:
                delay = _compute_retry_delay_s(response, attempt=attempt, base_delay_s=retry_base_delay_s)
                await asyncio.sleep(delay)
                continue
            raise last_error

        if response.status_code >= 400:
            raise VisionAdapterError(f"{model_id}: HTTP {response.status_code}: {response.text[:256]}")

        return response

    raise VisionAdapterError(f"{model_id}: request failed: {last_error}")


def _extract_anthropic_text(payload: object, *, model_id: str) -> str:
    root = _as_str_mapping(payload)
    if root is None:
        raise VisionAdapterError(f"{model_id}: unexpected response body type {type(payload).__name__}")
    content_raw = root.get("content")
    if not isinstance(content_raw, list) or not content_raw:
        raise VisionAdapterError(f"{model_id}: response missing non-empty 'content'")
    parts: list[str] = []
    for block in cast("list[object]", content_raw):
        block_map = _as_str_mapping(block)
        if (
            block_map is not None
            and block_map.get("type") == "text"
            and isinstance(block_map.get("text"), str)
        ):
            parts.append(str(block_map["text"]))
    if not parts:
        raise VisionAdapterError(f"{model_id}: response content missing text blocks")
    return "".join(parts)


def _extract_openai_text(payload: object, *, model_id: str) -> str:
    root = _as_str_mapping(payload)
    if root is None:
        raise VisionAdapterError(f"{model_id}: unexpected response body type {type(payload).__name__}")
    choices_raw = root.get("choices")
    if not isinstance(choices_raw, list) or not choices_raw:
        raise VisionAdapterError(f"{model_id}: response missing non-empty 'choices'")
    first = _as_str_mapping(cast("list[object]", choices_raw)[0])
    if first is None:
        raise VisionAdapterError(f"{model_id}: first choice is not an object")
    message = _as_str_mapping(first.get("message"))
    if message is None:
        raise VisionAdapterError(f"{model_id}: choice missing 'message' object")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in cast("list[object]", content):
            block_map = _as_str_mapping(block)
            if block_map is not None and isinstance(block_map.get("text"), str):
                parts.append(str(block_map["text"]))
        if parts:
            return "".join(parts)
    raise VisionAdapterError(f"{model_id}: message missing text content")


@final
class AnthropicVisionRunner:
    """Structural ``IVisionModelRunner`` for the Anthropic Messages API."""

    def __init__(
        self,
        config: AnthropicCloudConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not config.api_key.strip():
            raise MissingCredentialsError(
                f"{config.model_id}: missing Anthropic API key (set ANTHROPIC_API_KEY)"
            )
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._external_client = client
        self._semaphore = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_id(self) -> str:
        """Canonical ``anthropic:<model>`` identifier."""
        return self._config.model_id

    def _headers(self) -> dict[str, str]:
        return {
            "content-type": "application/json",
            "x-api-key": self._config.api_key,
            "anthropic-version": self._config.anthropic_version,
        }

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        """Send a base64 page image to ``POST /messages`` and parse/clamp the response."""
        encoded = base64.b64encode(request.image_bytes).decode("ascii")
        body: dict[str, object] = {
            "model": self._config.model_name,
            "max_tokens": self._config.max_tokens,
            "temperature": self._config.temperature,
            "system": _SYSTEM_PROMPT,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": request.mime_type,
                                "data": encoded,
                            },
                        },
                        {
                            "type": "text",
                            "text": _build_cloud_prompt(request),
                        },
                    ],
                }
            ],
        }
        url = f"{self._base_url}/messages"
        async with self._semaphore:
            if self._external_client is not None:
                response = await _post_with_retry(
                    client=self._external_client,
                    url=url,
                    headers=self._headers(),
                    body=body,
                    model_id=self._config.model_id,
                    timeout_s=self._config.timeout_s,
                    max_retries=self._config.max_retries,
                    retry_base_delay_s=self._config.retry_base_delay_s,
                )
            else:
                async with httpx.AsyncClient() as owned_client:
                    response = await _post_with_retry(
                        client=owned_client,
                        url=url,
                        headers=self._headers(),
                        body=body,
                        model_id=self._config.model_id,
                        timeout_s=self._config.timeout_s,
                        max_retries=self._config.max_retries,
                        retry_base_delay_s=self._config.retry_base_delay_s,
                    )

        try:
            decoded = cast("object", response.json())
        except json.JSONDecodeError as exc:
            raise VisionAdapterError(
                f"{self._config.model_id}: invalid JSON HTTP response: {exc.msg}"
            ) from exc

        raw_content = _extract_anthropic_text(decoded, model_id=self._config.model_id)
        return parse_vision_label_response(
            raw_content,
            model_id=self._config.model_id,
            page_idx=request.page_idx,
        )

    async def health_check(self) -> AdapterHealth:
        """Verify Anthropic API reachability and model availability via ``GET /models/{model}``."""
        url = f"{self._base_url}/models/{self._config.model_name}"
        try:
            if self._external_client is not None:
                response = await self._external_client.get(
                    url,
                    headers=self._headers(),
                    timeout=min(10.0, self._config.timeout_s),
                )
            else:
                async with httpx.AsyncClient() as owned_client:
                    response = await owned_client.get(
                        url,
                        headers=self._headers(),
                        timeout=min(10.0, self._config.timeout_s),
                    )
        except httpx.HTTPError as exc:
            return AdapterHealth(
                model_id=self._config.model_id,
                healthy=False,
                detail=f"unreachable: {exc}",
            )

        if response.status_code != 200:
            return AdapterHealth(
                model_id=self._config.model_id,
                healthy=False,
                detail=f"HTTP {response.status_code}",
            )

        return AdapterHealth(model_id=self._config.model_id, healthy=True, detail="ok")


@final
class OpenAIVisionRunner:
    """Structural ``IVisionModelRunner`` for the OpenAI Chat Completions API."""

    def __init__(
        self,
        config: OpenAICloudConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not config.api_key.strip():
            raise MissingCredentialsError(f"{config.model_id}: missing OpenAI API key (set OPENAI_API_KEY)")
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._external_client = client
        self._semaphore = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_id(self) -> str:
        """Canonical ``openai:<model>`` identifier."""
        return self._config.model_id

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
        }

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        """Send a base64 page image to ``POST /chat/completions`` and parse/clamp the response."""
        encoded = base64.b64encode(request.image_bytes).decode("ascii")
        data_url = f"data:{request.mime_type};base64,{encoded}"
        body: dict[str, object] = {
            "model": self._config.model_name,
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _build_cloud_prompt(request)},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        url = f"{self._base_url}/chat/completions"
        async with self._semaphore:
            if self._external_client is not None:
                response = await _post_with_retry(
                    client=self._external_client,
                    url=url,
                    headers=self._headers(),
                    body=body,
                    model_id=self._config.model_id,
                    timeout_s=self._config.timeout_s,
                    max_retries=self._config.max_retries,
                    retry_base_delay_s=self._config.retry_base_delay_s,
                )
            else:
                async with httpx.AsyncClient() as owned_client:
                    response = await _post_with_retry(
                        client=owned_client,
                        url=url,
                        headers=self._headers(),
                        body=body,
                        model_id=self._config.model_id,
                        timeout_s=self._config.timeout_s,
                        max_retries=self._config.max_retries,
                        retry_base_delay_s=self._config.retry_base_delay_s,
                    )

        try:
            decoded = cast("object", response.json())
        except json.JSONDecodeError as exc:
            raise VisionAdapterError(
                f"{self._config.model_id}: invalid JSON HTTP response: {exc.msg}"
            ) from exc

        raw_content = _extract_openai_text(decoded, model_id=self._config.model_id)
        return parse_vision_label_response(
            raw_content,
            model_id=self._config.model_id,
            page_idx=request.page_idx,
        )

    async def health_check(self) -> AdapterHealth:
        """Verify OpenAI API reachability and model availability via ``GET /models/{model}``."""
        url = f"{self._base_url}/models/{self._config.model_name}"
        try:
            if self._external_client is not None:
                response = await self._external_client.get(
                    url,
                    headers=self._headers(),
                    timeout=min(10.0, self._config.timeout_s),
                )
            else:
                async with httpx.AsyncClient() as owned_client:
                    response = await owned_client.get(
                        url,
                        headers=self._headers(),
                        timeout=min(10.0, self._config.timeout_s),
                    )
        except httpx.HTTPError as exc:
            return AdapterHealth(
                model_id=self._config.model_id,
                healthy=False,
                detail=f"unreachable: {exc}",
            )

        if response.status_code != 200:
            return AdapterHealth(
                model_id=self._config.model_id,
                healthy=False,
                detail=f"HTTP {response.status_code}",
            )

        return AdapterHealth(model_id=self._config.model_id, healthy=True, detail="ok")
