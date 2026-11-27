"""The LLM client's fallback order and circuit breaker, with a scripted provider."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from concall.core.errors import UpstreamError
from concall.summarize.llm.breaker import Target
from concall.summarize.llm.client import LlmClient, json_schema_for
from concall.summarize.llm.provider import FailureKind, ProviderError, RawResult, classify_api_error


class Answer(BaseModel):
    value: int


class Scripted:
    """Fails according to `script[(model, key)]`, otherwise answers {"value": 1}."""

    def __init__(self, script: dict[tuple[str, int], FailureKind | str]) -> None:
        self.script = script
        self.calls: list[tuple[str, int]] = []

    async def generate(self, target: Target, **_: Any) -> RawResult:
        self.calls.append((target.model, target.key))
        outcome = self.script.get((target.model, target.key))
        if isinstance(outcome, FailureKind):
            raise ProviderError(outcome, "scripted")
        return RawResult(text=outcome or '{"value": 1}', tokens_in=10, tokens_out=5)


def _client(provider: Scripted, keys: int = 3) -> LlmClient:
    return LlmClient(provider, models=["big", "small"], key_count=keys, max_rounds=1)


async def _ask(client: LlmClient) -> Answer:
    return await client.generate_json(task="t", system="s", prompt="p", schema=Answer)


async def test_first_model_first_key_answers() -> None:
    provider = Scripted({})
    assert (await _ask(_client(provider))).value == 1
    assert provider.calls == [("big", 0)]


async def test_quota_moves_to_next_key_and_skips_that_key_afterwards() -> None:
    provider = Scripted({("big", 0): FailureKind.QUOTA_MINUTE})
    client = _client(provider)
    await _ask(client)
    assert provider.calls == [("big", 0), ("big", 1)]
    provider.calls.clear()
    await _ask(client)  # rotation starts at key 1 now; key 0 is skipped while its breaker is open
    await _ask(client)
    await _ask(client)
    assert ("big", 0) not in provider.calls


async def test_single_overload_tries_the_next_key() -> None:
    provider = Scripted({("big", 0): FailureKind.OVERLOADED})
    await _ask(_client(provider))
    # One 503 is noise: try the model on the next key before moving on.
    assert provider.calls == [("big", 0), ("big", 1)]


async def test_repeated_overload_skips_the_model_on_every_key() -> None:
    provider = Scripted({("big", 0): FailureKind.OVERLOADED, ("big", 1): FailureKind.OVERLOADED})
    client = _client(provider)
    await _ask(client)
    assert provider.calls == [("big", 0), ("big", 1), ("small", 0)]
    provider.calls.clear()
    await _ask(client)  # the model is skipped on every key while its breaker is open
    assert all(model == "small" for model, _ in provider.calls)


async def test_invalid_json_is_retried_then_model_is_passed_over() -> None:
    provider = Scripted({("big", 0): "not json", ("big", 1): '{"value": "x"}'})
    assert (await _ask(_client(provider))).value == 1
    assert provider.calls == [("big", 0), ("big", 1), ("small", 0)]


async def test_everything_failing_raises_a_retryable_upstream_error() -> None:
    script = {(m, k): FailureKind.SERVER for m in ("big", "small") for k in range(2)}
    with pytest.raises(UpstreamError) as err:
        await _ask(_client(Scripted(script), keys=2))
    assert err.value.retryable


def test_error_classification() -> None:
    assert (
        classify_api_error(429, "RESOURCE_EXHAUSTED quota GenerateRequestsPerDayPerProjectPerModel")
        is FailureKind.QUOTA_DAY
    )
    assert (
        classify_api_error(429, "RESOURCE_EXHAUSTED You exceeded your current quota")
        is FailureKind.QUOTA_MINUTE
    )
    assert (
        classify_api_error(503, "UNAVAILABLE This model is currently experiencing high demand")
        is FailureKind.OVERLOADED
    )
    assert (
        classify_api_error(404, "models/gemini-2.5-flash is no longer available")
        is FailureKind.NOT_FOUND
    )
    assert classify_api_error(400, "INVALID_ARGUMENT") is FailureKind.BAD_REQUEST
    assert classify_api_error(500, "INTERNAL") is FailureKind.SERVER


def test_schema_has_no_refs() -> None:
    from concall.summarize.schema import ChunkNotes, ReduceOutput

    for model in (ChunkNotes, ReduceOutput):
        text = str(json_schema_for(model))
        assert "$ref" not in text and "'title'" not in text


async def test_truncated_or_blocked_answers_count_as_bad_output() -> None:
    provider = Scripted(
        {(m, k): FailureKind.BAD_OUTPUT for m in ("big", "small") for k in range(3)}
    )
    client = LlmClient(provider, models=["big", "small"], key_count=3, max_rounds=4)
    with pytest.raises(UpstreamError):
        await _ask(client)
    # Two tries per model for the whole call, not every key on every round.
    assert len(provider.calls) == 4


async def test_bad_request_skips_the_model_for_this_call_only() -> None:
    provider = Scripted({("big", 0): FailureKind.BAD_REQUEST})
    client = _client(provider)
    await _ask(client)
    assert provider.calls == [("big", 0), ("small", 0)]
    provider.calls.clear()
    provider.script.clear()
    await _ask(client)
    assert provider.calls[0][0] == "big"


def test_pacific_midnight_accounts_for_dst_change() -> None:
    from datetime import datetime

    from concall.summarize.llm.breaker import PACIFIC, seconds_until_pacific_midnight

    # 1 Nov 2026, 01:30 PDT: the clocks go back an hour before midnight.
    now = datetime(2026, 11, 1, 1, 30, tzinfo=PACIFIC).timestamp()
    assert seconds_until_pacific_midnight(now) == pytest.approx((22.5 + 1 + 1 / 60) * 3600)
