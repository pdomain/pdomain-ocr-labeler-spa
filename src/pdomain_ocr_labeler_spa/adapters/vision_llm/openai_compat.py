"""Local OpenAI-compatible vision-LLM adapter (Ollama and vLLM).

Communicates with ``/v1/chat/completions`` and ``/v1/models`` over
``httpx.AsyncClient`` with bounded concurrency and exponential backoff.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast, final

import httpx

from pdomain_ocr_labeler_spa.adapters.vision_llm.parsing import (
    parse_vision_label_response,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    AdapterHealth,
    BookContextSummary,
    VisionLabelRequest,
    VisionLabelResponse,
)

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


class VisionAdapterError(RuntimeError):
    """Raised when a vision-LLM HTTP request fails after retries."""


@dataclass(frozen=True, slots=True)
class OpenAICompatConfig:
    """Configuration for a local OpenAI-compatible vision-LLM endpoint."""

    model_id: str
    model_name: str
    base_url: str
    api_key: str | None = None
    timeout_s: float = 120.0
    max_concurrency: int = 2
    max_retries: int = 2
    retry_base_delay_s: float = 0.5
    temperature: float = 0.0
    use_json_format: bool = True


def _build_prompt(request: VisionLabelRequest) -> str:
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


def _extract_message_content(payload: object, *, model_id: str) -> str:
    root = _as_str_mapping(payload)
    if root is None:
        raise VisionAdapterError(f"{model_id}: unexpected response body type {type(payload).__name__}")
    choices_raw = root.get("choices")
    if not isinstance(choices_raw, list) or not choices_raw:
        raise VisionAdapterError(f"{model_id}: response missing non-empty 'choices'")
    choices = cast("list[object]", choices_raw)
    first = _as_str_mapping(choices[0])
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
class OpenAICompatVisionRunner:
    """Structural ``IVisionModelRunner`` for Ollama and vLLM OpenAI-compatible APIs."""

    def __init__(
        self,
        config: OpenAICompatConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._external_client = client
        self._semaphore = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_id(self) -> str:
        """Canonical ``<provider>:<model>`` identifier."""
        return self._config.model_id

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        return headers

    async def _post_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        body: dict[str, object],
    ) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(self._config.max_retries + 1):
            try:
                response = await client.post(
                    url,
                    json=body,
                    headers=self._headers(),
                    timeout=self._config.timeout_s,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self._config.max_retries:
                    delay = self._config.retry_base_delay_s * float(1 << attempt)
                    await asyncio.sleep(delay)
                    continue
                raise VisionAdapterError(
                    f"{self._config.model_id}: request failed after {attempt + 1} attempts: {exc}"
                ) from exc

            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_error = VisionAdapterError(f"{self._config.model_id}: HTTP {response.status_code}")
                if attempt < self._config.max_retries:
                    delay = self._config.retry_base_delay_s * float(1 << attempt)
                    await asyncio.sleep(delay)
                    continue
                raise last_error

            if response.status_code >= 400:
                raise VisionAdapterError(
                    f"{self._config.model_id}: HTTP {response.status_code}: {response.text[:256]}"
                )

            return response

        raise VisionAdapterError(f"{self._config.model_id}: request failed: {last_error}")

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        """Encode the page image, call ``/chat/completions``, and parse/clamp the response."""
        encoded = base64.b64encode(request.image_bytes).decode("ascii")
        data_url = f"data:{request.mime_type};base64,{encoded}"
        body: dict[str, object] = {
            "model": self._config.model_name,
            "temperature": self._config.temperature,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise OCR and document layout labeling assistant. "
                        "Respond only with valid JSON."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _build_prompt(request)},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        if self._config.use_json_format:
            body["response_format"] = {"type": "json_object"}

        url = f"{self._base_url}/chat/completions"
        async with self._semaphore:
            if self._external_client is not None:
                response = await self._post_with_retry(self._external_client, url, body)
            else:
                async with httpx.AsyncClient() as owned_client:
                    response = await self._post_with_retry(owned_client, url, body)

        try:
            decoded = cast("object", response.json())
        except json.JSONDecodeError as exc:
            raise VisionAdapterError(
                f"{self._config.model_id}: invalid JSON HTTP response: {exc.msg}"
            ) from exc

        raw_content = _extract_message_content(decoded, model_id=self._config.model_id)
        return parse_vision_label_response(
            raw_content,
            model_id=self._config.model_id,
            page_idx=request.page_idx,
        )

    async def health_check(self) -> AdapterHealth:
        """Verify endpoint reachability and model availability via ``GET /models``."""
        url = f"{self._base_url}/models"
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

        try:
            payload = cast("object", response.json())
        except json.JSONDecodeError:
            return AdapterHealth(
                model_id=self._config.model_id,
                healthy=False,
                detail="invalid JSON from /models",
            )

        root = _as_str_mapping(payload)
        if root is not None and isinstance(root.get("data"), list):
            available: set[str] = set()
            for entry in cast("list[object]", root["data"]):
                entry_map = _as_str_mapping(entry)
                if entry_map is not None and entry_map.get("id") is not None:
                    available.add(str(entry_map["id"]))
            if available and self._config.model_name not in available:
                return AdapterHealth(
                    model_id=self._config.model_id,
                    healthy=False,
                    detail=f"model {self._config.model_name!r} not listed at {self._base_url}",
                )

        return AdapterHealth(model_id=self._config.model_id, healthy=True, detail="ok")
