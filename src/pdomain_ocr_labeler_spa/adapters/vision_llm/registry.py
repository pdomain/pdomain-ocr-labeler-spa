"""Registry resolving configured vision-LLM runner specs to concrete adapters."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import TYPE_CHECKING

from pdomain_ocr_labeler_spa.adapters.vision_llm.cloud import (
    DEFAULT_ANTHROPIC_BASE_URL,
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
)

if TYPE_CHECKING:
    import httpx

    from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import IVisionModelRunner
    from pdomain_ocr_labeler_spa.settings import Settings


class UnknownVisionProviderError(ValueError):
    """Raised when a vision-LLM runner spec names an unsupported provider."""


def parse_model_spec(spec: str) -> tuple[str, str]:
    """Split ``<provider>:<model_name>`` into ``(provider, model_name)``."""
    stripped = spec.strip()
    provider, sep, model_name = stripped.partition(":")
    if not sep or not provider.strip() or not model_name.strip():
        raise UnknownVisionProviderError(
            f"Invalid vision model spec {spec!r}; expected '<provider>:<model_name>'"
        )
    return provider.strip().lower(), model_name.strip()


def build_vision_runner(
    spec: str,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> IVisionModelRunner:
    """Instantiate one ``IVisionModelRunner`` from a canonical ``<provider>:<model>`` spec."""
    provider, model_name = parse_model_spec(spec)
    canonical_id = f"{provider}:{model_name}"

    if provider == "ollama":
        return OpenAICompatVisionRunner(
            OpenAICompatConfig(
                model_id=canonical_id,
                model_name=model_name,
                base_url=settings.autolabel_ollama_base_url,
                timeout_s=settings.autolabel_timeout_s,
                max_concurrency=settings.autolabel_max_concurrency,
                max_retries=settings.autolabel_max_retries,
            ),
            client=client,
        )

    if provider == "vllm":
        return OpenAICompatVisionRunner(
            OpenAICompatConfig(
                model_id=canonical_id,
                model_name=model_name,
                base_url=settings.autolabel_vllm_base_url,
                api_key=settings.autolabel_vllm_api_key,
                timeout_s=settings.autolabel_timeout_s,
                max_concurrency=settings.autolabel_max_concurrency,
                max_retries=settings.autolabel_max_retries,
            ),
            client=client,
        )

    if provider == "anthropic":
        api_key = (
            os.environ.get("PDLABELER_AUTOLABEL_ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_API_KEY")
            or ""
        ).strip()
        if not api_key:
            msg = (
                f"{canonical_id}: missing Anthropic API key "
                + "(set ANTHROPIC_API_KEY or PDLABELER_AUTOLABEL_ANTHROPIC_API_KEY)"
            )
            raise MissingCredentialsError(msg)
        base_url = (
            os.environ.get("PDLABELER_AUTOLABEL_ANTHROPIC_BASE_URL")
            or os.environ.get("ANTHROPIC_BASE_URL")
            or DEFAULT_ANTHROPIC_BASE_URL
        ).strip()
        return AnthropicVisionRunner(
            AnthropicCloudConfig(
                model_id=canonical_id,
                model_name=model_name,
                api_key=api_key,
                base_url=base_url,
                timeout_s=settings.autolabel_timeout_s,
                max_concurrency=settings.autolabel_max_concurrency,
                max_retries=settings.autolabel_max_retries,
            ),
            client=client,
        )

    if provider == "openai":
        api_key = (
            os.environ.get("PDLABELER_AUTOLABEL_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        ).strip()
        if not api_key:
            msg = (
                f"{canonical_id}: missing OpenAI API key "
                + "(set OPENAI_API_KEY or PDLABELER_AUTOLABEL_OPENAI_API_KEY)"
            )
            raise MissingCredentialsError(msg)
        base_url = (
            os.environ.get("PDLABELER_AUTOLABEL_OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_BASE_URL
        ).strip()
        return OpenAIVisionRunner(
            OpenAICloudConfig(
                model_id=canonical_id,
                model_name=model_name,
                api_key=api_key,
                base_url=base_url,
                timeout_s=settings.autolabel_timeout_s,
                max_concurrency=settings.autolabel_max_concurrency,
                max_retries=settings.autolabel_max_retries,
            ),
            client=client,
        )

    raise UnknownVisionProviderError(f"Unsupported vision-LLM provider {provider!r} in {spec!r}")


def build_vision_runners(
    specs: Sequence[str],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> list[IVisionModelRunner]:
    """Instantiate a list of ``IVisionModelRunner`` instances from canonical specs."""
    return [build_vision_runner(spec, settings=settings, client=client) for spec in specs]
