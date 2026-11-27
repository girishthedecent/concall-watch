"""The only module that talks to the Gemini SDK.

It turns every SDK failure into a `ProviderError` with a `kind`, so the client can decide what
to skip without knowing SDK exception types or message formats.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from concall.summarize.llm.breaker import Target


class FailureKind(StrEnum):
    QUOTA_MINUTE = "quota_minute"
    QUOTA_DAY = "quota_day"
    OVERLOADED = "overloaded"
    NOT_FOUND = "not_found"
    AUTH = "auth"
    BAD_REQUEST = "bad_request"
    BAD_OUTPUT = "bad_output"  # answered, but not JSON matching the schema
    SERVER = "server"
    TIMEOUT = "timeout"
    NETWORK = "network"


class ProviderError(Exception):
    def __init__(self, kind: FailureKind, message: str, status: int | None = None) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.status = status
        self.message = message


@dataclass(slots=True)
class RawResult:
    text: str
    tokens_in: int
    tokens_out: int


class Provider(Protocol):
    async def generate(
        self,
        target: Target,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, Any],
        max_output_tokens: int,
        temperature: float,
        timeout: float,
        thinking: str | None = None,
    ) -> RawResult: ...


def classify_api_error(status: int | None, message: str) -> FailureKind:
    text = message.lower()
    if status == 429 or "resource_exhausted" in text or "quota" in text:
        # Gemini names the exhausted quota, e.g. "GenerateRequestsPerDayPerProjectPerModel".
        return (
            FailureKind.QUOTA_DAY
            if re.search(r"per\s*day|perday|daily", text)
            else FailureKind.QUOTA_MINUTE
        )
    if status == 503 or "overloaded" in text or "high demand" in text or "unavailable" in text:
        return FailureKind.OVERLOADED
    if status == 404 or "no longer available" in text or "not found" in text:
        return FailureKind.NOT_FOUND
    if status in (401, 403) or "api key" in text or "permission" in text:
        return FailureKind.AUTH
    if status is not None and 400 <= status < 500:
        return FailureKind.BAD_REQUEST
    return FailureKind.SERVER


class GeminiProvider:
    def __init__(self, api_keys: list[str]) -> None:
        if not api_keys:
            raise ValueError("No Gemini API keys configured (GEMINI_API_KEYS)")
        self._keys = api_keys
        self._clients: dict[int, Any] = {}

    @property
    def key_count(self) -> int:
        return len(self._keys)

    def _client(self, key: int) -> Any:
        if key not in self._clients:
            from google import genai
            from google.genai import types

            # The SDK's own retries are off: retrying, waiting and falling back are ours.
            self._clients[key] = genai.Client(
                api_key=self._keys[key],
                http_options=types.HttpOptions(
                    # Preview models are only served on v1beta.
                    api_version="v1beta",
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._clients[key]

    async def generate(
        self,
        target: Target,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, Any],
        max_output_tokens: int,
        temperature: float,
        timeout: float,
        thinking: str | None = None,
    ) -> RawResult:
        from google.genai import errors, types

        def config(with_thinking: bool) -> types.GenerateContentConfig:
            return types.GenerateContentConfig(
                system_instruction=system,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                response_json_schema=json_schema,
                thinking_config=types.ThinkingConfig(thinking_level=thinking)
                if thinking and with_thinking
                else None,
            )

        async def call(with_thinking: bool) -> Any:
            return await self._client(target.key).aio.models.generate_content(
                model=target.model, contents=prompt, config=config(with_thinking)
            )

        try:
            async with asyncio.timeout(timeout):
                try:
                    response = await call(with_thinking=True)
                except errors.ClientError as exc:
                    # A model without thinking levels rejects the setting; ask it plainly.
                    if not (thinking and exc.code == 400 and "think" in str(exc).lower()):
                        raise
                    response = await call(with_thinking=False)
        except TimeoutError as exc:
            raise ProviderError(FailureKind.TIMEOUT, f"no answer within {timeout:.0f}s") from exc
        except errors.APIError as exc:
            message = f"{exc.status or ''} {exc.message or ''}".strip()
            # The quota that ran out (per minute or per day) is only named in the details.
            kind = classify_api_error(exc.code, f"{message} {str(exc.details)[:4000]}")
            raise ProviderError(kind, message[:300], exc.code) from exc
        except Exception as exc:  # connection resets, DNS, TLS...
            raise ProviderError(FailureKind.NETWORK, f"{type(exc).__name__}: {exc}"[:300]) from exc

        text = response.text or ""
        finish = str(response.candidates[0].finish_reason or "") if response.candidates else ""
        if "MAX_TOKENS" in finish:
            raise ProviderError(FailureKind.BAD_OUTPUT, "output cut off at max_output_tokens")
        if not text.strip():
            reason = ""
            if response.candidates:
                reason = str(response.candidates[0].finish_reason or "")
            raise ProviderError(FailureKind.BAD_OUTPUT, f"empty response {reason}".strip())
        usage = response.usage_metadata
        return RawResult(
            text=text,
            tokens_in=(usage.prompt_token_count or 0) if usage else 0,
            tokens_out=((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0))
            if usage
            else 0,
        )
