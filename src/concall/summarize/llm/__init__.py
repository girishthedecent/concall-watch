"""LLM access: build a client from settings (real Gemini, or the scripted mock)."""

from __future__ import annotations

from concall.core.config import Settings
from concall.summarize.llm.client import LlmClient
from concall.summarize.llm.provider import GeminiProvider, Provider


def build_llm_client(settings: Settings, provider: Provider | None = None) -> LlmClient:
    if provider is None:
        if settings.llm_mock:
            from concall.summarize.llm.mock import MockProvider

            provider = MockProvider()
            key_count = 1
        else:
            keys = [k.get_secret_value() for k in settings.gemini_api_keys]
            provider = GeminiProvider(keys)
            key_count = len(keys)
    else:
        key_count = max(1, len(settings.gemini_api_keys))
    return LlmClient(
        provider,
        models=settings.llm_models,
        key_count=key_count,
        concurrency=settings.llm_concurrency,
        timeout=settings.llm_timeout_seconds,
        max_rounds=settings.llm_max_retries,
        quota_cooloff=settings.llm_quota_cooloff_seconds,
        overload_cooloff=settings.llm_overload_cooloff_seconds,
    )


__all__ = ["LlmClient", "build_llm_client"]
