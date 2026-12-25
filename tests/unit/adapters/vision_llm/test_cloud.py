"""Contract tests for cloud vision-LLM adapters (Anthropic and OpenAI)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm import (
    AnthropicCloudConfig,
    AnthropicVisionRunner,
    BookContextSummary,
    IVisionModelRunner,
    MissingCredentialsError,
    OpenAICloudConfig,
    OpenAIVisionRunner,
    VisionAdapterError,
    VisionLabelRequest,
    build_vision_runner,
)
from pdomain_ocr_labeler_spa.settings import Settings


def _sample_request() -> VisionLabelRequest:
    return VisionLabelRequest(
        image_bytes=b"\x89PNG\r\n\x1a\nfake",
        image_width=1200,
        image_height=1800,
        page_idx=7,
        book_context=BookContextSummary(
            running_headers=("PRIDE AND PREJUDICE",),
            page_number_pattern="top-outer Arabic",
            chapter_headings=("CHAPTER I",),
        ),
    )


def _sample_model_json() -> dict[str, object]:
    return {
        "page_kind": {"kind": "body", "confidence": 0.94},
        "words": [
            {"text": "Truth", "bbox": [-0.1, 0.1, 0.2, 0.15], "confidence": 1.2},
            {"text": "Bad", "bbox": [0.5, 0.5, 0.5, 0.6], "confidence": 0.8},
        ],
        "regions": [
            {"role": "paragraph", "bbox": [0.1, 0.1, 0.9, 0.8], "confidence": 0.91},
            {"role": "not_a_real_role", "bbox": [0.1, 0.2, 0.5, 0.3], "confidence": 0.5},
        ],
    }


def _anthropic_payload(content_obj: dict[str, object]) -> dict[str, object]:
    return {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": json.dumps(content_obj)}],
    }


def _openai_payload(content_obj: dict[str, object]) -> dict[str, object]:
    return {
        "id": "chatcmpl-cloud-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(content_obj)},
                "finish_reason": "stop",
            }
        ],
    }


@pytest.mark.asyncio
async def test_anthropic_label_page_contract() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-api-key")
        captured["version"] = request.headers.get("anthropic-version")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json=_anthropic_payload(_sample_model_json()))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = AnthropicVisionRunner(
        AnthropicCloudConfig(
            model_id="anthropic:claude-sonnet-4-5",
            model_name="claude-sonnet-4-5",
            api_key="sk-ant-test",
            retry_base_delay_s=0.0,
        ),
        client=client,
    )
    assert isinstance(runner, IVisionModelRunner)
    assert runner.model_id == "anthropic:claude-sonnet-4-5"

    resp = await runner.label_page(_sample_request())
    await client.aclose()

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["api_key"] == "sk-ant-test"
    assert captured["version"] == "2023-06-01"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "claude-sonnet-4-5"
    assert body["temperature"] == 0.0
    body_json = json.dumps(body)
    assert "PRIDE AND PREJUDICE" in body_json
    assert '"media_type": "image/png"' in body_json

    assert resp.model_id == "anthropic:claude-sonnet-4-5"
    assert resp.page_idx == 7
    assert resp.page_kind is not None
    assert resp.page_kind.kind == PageKind.BODY
    assert len(resp.words) == 1
    assert resp.words[0].text == "Truth"
    assert resp.words[0].bbox.x0 == 0.0
    assert resp.words[0].confidence == 1.0
    assert len(resp.regions) == 1
    assert resp.regions[0].role == RegionRole.PARAGRAPH
    assert resp.warnings.clamped_boxes == 1
    assert resp.warnings.dropped_degenerate_boxes == 1
    assert resp.warnings.rejected_labels == 1


@pytest.mark.asyncio
async def test_openai_cloud_label_page_contract_and_identical_normalization() -> None:
    captured: dict[str, object] = {}
    shared_payload = _sample_model_json()

    def openai_handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json=_openai_payload(shared_payload))

    def anthropic_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_anthropic_payload(shared_payload))

    openai_client = httpx.AsyncClient(transport=httpx.MockTransport(openai_handler))
    anthropic_client = httpx.AsyncClient(transport=httpx.MockTransport(anthropic_handler))

    openai_runner = OpenAIVisionRunner(
        OpenAICloudConfig(
            model_id="openai:gpt-4o",
            model_name="gpt-4o",
            api_key="sk-openai-test",
            retry_base_delay_s=0.0,
        ),
        client=openai_client,
    )
    anthropic_runner = AnthropicVisionRunner(
        AnthropicCloudConfig(
            model_id="anthropic:claude-sonnet-4-5",
            model_name="claude-sonnet-4-5",
            api_key="sk-ant-test",
            retry_base_delay_s=0.0,
        ),
        client=anthropic_client,
    )
    assert isinstance(openai_runner, IVisionModelRunner)

    req = _sample_request()
    openai_resp = await openai_runner.label_page(req)
    anthropic_resp = await anthropic_runner.label_page(req)
    await openai_client.aclose()
    await anthropic_client.aclose()

    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-openai-test"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "gpt-4o"
    assert body["response_format"] == {"type": "json_object"}
    assert "data:image/png;base64," in json.dumps(body)

    assert openai_resp.page_idx == anthropic_resp.page_idx
    assert openai_resp.page_kind == anthropic_resp.page_kind
    assert openai_resp.words == anthropic_resp.words
    assert openai_resp.regions == anthropic_resp.regions
    assert openai_resp.warnings == anthropic_resp.warnings


@pytest.mark.asyncio
async def test_cloud_rate_limit_backoff_respects_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"}, text="rate limited")
        if attempts == 2:
            return httpx.Response(529, text="overloaded")
        return httpx.Response(200, json=_anthropic_payload({"page_kind": "blank"}))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = AnthropicVisionRunner(
        AnthropicCloudConfig(
            model_id="anthropic:claude-sonnet-4-5",
            model_name="claude-sonnet-4-5",
            api_key="sk-ant-test",
            max_retries=2,
            retry_base_delay_s=0.5,
        ),
        client=client,
    )
    resp = await runner.label_page(_sample_request())
    await client.aclose()

    assert attempts == 3
    assert sleep_delays == [1.5, 1.0]
    assert resp.page_kind is not None
    assert resp.page_kind.kind == PageKind.BLANK


@pytest.mark.asyncio
async def test_cloud_non_retryable_401_fails_immediately() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, text="invalid api key")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = OpenAIVisionRunner(
        OpenAICloudConfig(
            model_id="openai:gpt-4o",
            model_name="gpt-4o",
            api_key="sk-bad",
            max_retries=3,
            retry_base_delay_s=0.0,
        ),
        client=client,
    )
    with pytest.raises(VisionAdapterError, match="HTTP 401"):
        _ = await runner.label_page(_sample_request())
    await client.aclose()
    assert attempts == 1


@pytest.mark.asyncio
async def test_cloud_health_check_states() -> None:
    def ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "gpt-4o"})

    def auth_fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    def net_fail_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns failure")

    cfg = OpenAICloudConfig(model_id="openai:gpt-4o", model_name="gpt-4o", api_key="sk-test")

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(ok_handler))
    h1 = await OpenAIVisionRunner(cfg, client=c1).health_check()
    await c1.aclose()
    assert h1.healthy is True

    c2 = httpx.AsyncClient(transport=httpx.MockTransport(auth_fail_handler))
    h2 = await OpenAIVisionRunner(cfg, client=c2).health_check()
    await c2.aclose()
    assert h2.healthy is False
    assert "HTTP 401" in h2.detail

    c3 = httpx.AsyncClient(transport=httpx.MockTransport(net_fail_handler))
    h3 = await OpenAIVisionRunner(cfg, client=c3).health_check()
    await c3.aclose()
    assert h3.healthy is False
    assert "unreachable" in h3.detail


def test_missing_credentials_fail_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY",
        "PDLABELER_AUTOLABEL_ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "PDLABELER_AUTOLABEL_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = Settings()

    with pytest.raises(MissingCredentialsError, match="ANTHROPIC_API_KEY"):
        _ = build_vision_runner("anthropic:claude-sonnet-4-5", settings=settings)

    with pytest.raises(MissingCredentialsError, match="OPENAI_API_KEY"):
        _ = build_vision_runner("openai:gpt-4o", settings=settings)

    with pytest.raises(MissingCredentialsError):
        _ = AnthropicVisionRunner(
            AnthropicCloudConfig(
                model_id="anthropic:claude-sonnet-4-5",
                model_name="claude-sonnet-4-5",
                api_key="   ",
            )
        )

    with pytest.raises(MissingCredentialsError):
        _ = OpenAIVisionRunner(
            OpenAICloudConfig(
                model_id="openai:gpt-4o",
                model_name="gpt-4o",
                api_key="",
            )
        )


def test_registry_resolves_cloud_runners_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-env")
    settings = Settings()

    ant = build_vision_runner("anthropic:claude-sonnet-4-5", settings=settings)
    oai = build_vision_runner("openai:gpt-4o", settings=settings)

    assert isinstance(ant, AnthropicVisionRunner)
    assert isinstance(ant, IVisionModelRunner)
    assert ant.model_id == "anthropic:claude-sonnet-4-5"

    assert isinstance(oai, OpenAIVisionRunner)
    assert isinstance(oai, IVisionModelRunner)
    assert oai.model_id == "openai:gpt-4o"
