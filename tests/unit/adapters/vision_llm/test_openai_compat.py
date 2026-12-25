"""Contract tests for the local OpenAI-compatible vision-LLM adapter and registry."""

from __future__ import annotations

import json

import httpx
import pytest
from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm import (
    BookContextSummary,
    IVisionModelRunner,
    OpenAICompatConfig,
    OpenAICompatVisionRunner,
    UnknownVisionProviderError,
    VisionAdapterError,
    VisionLabelRequest,
    build_vision_runner,
    build_vision_runners,
    parse_model_spec,
)
from pdomain_ocr_labeler_spa.settings import Settings


def _chat_completion_payload(content_obj: dict[str, object]) -> dict[str, object]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(content_obj)},
                "finish_reason": "stop",
            }
        ],
    }


def _sample_request() -> VisionLabelRequest:
    return VisionLabelRequest(
        image_bytes=b"\x89PNG\r\n\x1a\nfake",
        image_width=1000,
        image_height=1600,
        page_idx=4,
        book_context=BookContextSummary(
            running_headers=("THE ODYSSEY",),
            page_number_pattern="top-outer Arabic",
        ),
    )


@pytest.mark.asyncio
async def test_openai_compat_label_page_contract() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json=_chat_completion_payload(
                {
                    "page_kind": {"kind": "body", "confidence": 0.96},
                    "words": [{"text": "Hello", "bbox": [-0.05, 0.1, 0.2, 0.15], "confidence": 0.91}],
                    "regions": [{"role": "paragraph", "bbox": [0.1, 0.1, 0.9, 0.8], "confidence": 0.89}],
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = OpenAICompatVisionRunner(
        OpenAICompatConfig(
            model_id="vllm:internvl2.5-8b",
            model_name="internvl2.5-8b",
            base_url="http://127.0.0.1:8000/v1",
            api_key="secret-token",
            retry_base_delay_s=0.0,
        ),
        client=client,
    )
    assert isinstance(runner, IVisionModelRunner)
    assert runner.model_id == "vllm:internvl2.5-8b"

    resp = await runner.label_page(_sample_request())
    await client.aclose()

    assert captured["url"] == "http://127.0.0.1:8000/v1/chat/completions"
    assert captured["auth"] == "Bearer secret-token"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "internvl2.5-8b"
    assert body["temperature"] == 0.0
    assert body["response_format"] == {"type": "json_object"}
    body_json = json.dumps(body)
    assert "THE ODYSSEY" in body_json
    assert "data:image/png;base64," in body_json

    assert resp.page_idx == 4
    assert resp.page_kind is not None
    assert resp.page_kind.kind == PageKind.BODY
    assert resp.words[0].bbox.x0 == 0.0
    assert resp.warnings.clamped_boxes == 1
    assert resp.regions[0].role == RegionRole.PARAGRAPH


@pytest.mark.asyncio
async def test_openai_compat_retries_transient_503_and_timeout() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out")
        if attempts == 2:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(
            200,
            json=_chat_completion_payload({"page_kind": "blank"}),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = OpenAICompatVisionRunner(
        OpenAICompatConfig(
            model_id="ollama:qwen2.5vl:7b",
            model_name="qwen2.5vl:7b",
            base_url="http://127.0.0.1:11434/v1",
            max_retries=2,
            retry_base_delay_s=0.0,
        ),
        client=client,
    )
    resp = await runner.label_page(_sample_request())
    await client.aclose()

    assert attempts == 3
    assert resp.page_kind is not None
    assert resp.page_kind.kind == PageKind.BLANK


@pytest.mark.asyncio
async def test_openai_compat_non_retryable_400_fails_immediately() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, text="bad request")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = OpenAICompatVisionRunner(
        OpenAICompatConfig(
            model_id="ollama:qwen2.5vl:7b",
            model_name="qwen2.5vl:7b",
            base_url="http://127.0.0.1:11434/v1",
            max_retries=3,
            retry_base_delay_s=0.0,
        ),
        client=client,
    )
    with pytest.raises(VisionAdapterError, match="HTTP 400"):
        _ = await runner.label_page(_sample_request())
    await client.aclose()
    assert attempts == 1


@pytest.mark.asyncio
async def test_openai_compat_health_check_states() -> None:
    def healthy_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "qwen2.5vl:7b"}]})

    def missing_model_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "other-model"}]})

    def error_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    cfg = OpenAICompatConfig(
        model_id="ollama:qwen2.5vl:7b",
        model_name="qwen2.5vl:7b",
        base_url="http://127.0.0.1:11434/v1",
    )

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(healthy_handler))
    h1 = await OpenAICompatVisionRunner(cfg, client=c1).health_check()
    await c1.aclose()
    assert h1.healthy is True

    c2 = httpx.AsyncClient(transport=httpx.MockTransport(missing_model_handler))
    h2 = await OpenAICompatVisionRunner(cfg, client=c2).health_check()
    await c2.aclose()
    assert h2.healthy is False
    assert "not listed" in h2.detail

    c3 = httpx.AsyncClient(transport=httpx.MockTransport(error_handler))
    h3 = await OpenAICompatVisionRunner(cfg, client=c3).health_check()
    await c3.aclose()
    assert h3.healthy is False
    assert "unreachable" in h3.detail


def test_registry_builds_local_runners_and_rejects_unknown() -> None:
    settings = Settings()
    assert parse_model_spec("ollama:qwen2.5vl:7b") == ("ollama", "qwen2.5vl:7b")

    runners = build_vision_runners(
        ["ollama:qwen2.5vl:7b", "vllm:internvl2.5-8b"],
        settings=settings,
    )
    assert [r.model_id for r in runners] == ["ollama:qwen2.5vl:7b", "vllm:internvl2.5-8b"]
    assert all(isinstance(r, IVisionModelRunner) for r in runners)

    with pytest.raises(UnknownVisionProviderError):
        _ = build_vision_runner("badspec", settings=settings)

    with pytest.raises(UnknownVisionProviderError):
        _ = build_vision_runner("unknown:model", settings=settings)
