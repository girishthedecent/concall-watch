"""LLM client: structured JSON calls with key rotation, model fallback and a circuit breaker.

Order of attempts for one call: model 1 on every key (starting from a rotating key, so
parallel calls spread over all keys), then model 2 on every key, and so on. Targets the
breaker has open are skipped. If everything is open, the call waits for the earliest one to
reopen (when that's soon) instead of failing.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from concall.core.errors import UpstreamError
from concall.summarize.llm.breaker import CircuitBreaker, Target, seconds_until_pacific_midnight
from concall.summarize.llm.provider import FailureKind, Provider, ProviderError

log = logging.getLogger(__name__)

# How long a call may wait for a skipped target to come back before giving up (the job queue
# retries later anyway).
MAX_WAIT_FOR_REOPEN_S = 75.0
# A model that keeps returning invalid JSON is passed over after this many tries.
MAX_BAD_OUTPUTS_PER_MODEL = 2
OVERLOADS_BEFORE_SKIPPING_MODEL = 2


@dataclass(slots=True)
class CallInfo:
    task: str
    model: str
    key: int
    attempts: int
    fallback_used: bool
    latency_ms: int
    tokens_in: int
    tokens_out: int


@dataclass
class LlmStats:
    calls: list[CallInfo] = field(default_factory=list)

    @property
    def models_used(self) -> list[str]:
        return sorted({c.model for c in self.calls})

    @property
    def tokens(self) -> tuple[int, int]:
        return sum(c.tokens_in for c in self.calls), sum(c.tokens_out for c in self.calls)


def json_schema_for(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic's schema with `$ref`s inlined and titles dropped: the plainest form for the API."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: resolve(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    resolved: dict[str, Any] = resolve(schema)
    return resolved


class LlmClient:
    def __init__(
        self,
        provider: Provider,
        *,
        models: list[str],
        key_count: int,
        concurrency: int = 4,
        timeout: float = 120.0,
        max_rounds: int = 2,
        quota_cooloff: float = 65.0,
        overload_cooloff: float = 30.0,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        if not models or key_count < 1:
            raise ValueError("LlmClient needs at least one model and one key")
        self.provider = provider
        self.models = models
        self.key_count = key_count
        self.timeout = timeout
        self.max_rounds = max_rounds
        self.quota_cooloff = quota_cooloff
        self.overload_cooloff = overload_cooloff
        self.breaker = breaker or CircuitBreaker()
        self._semaphore = asyncio.Semaphore(concurrency)
        self._next_key = itertools.count()

    def _targets(self) -> list[Target]:
        start = next(self._next_key) % self.key_count
        keys = [(start + i) % self.key_count for i in range(self.key_count)]
        return [Target(model, key) for model in self.models for key in keys]

    async def generate_json[T: BaseModel](
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        max_output_tokens: int = 16384,
        temperature: float = 0.1,
        thinking: str | None = None,
        stats: LlmStats | None = None,
    ) -> T:
        json_schema = json_schema_for(schema)
        async with self._semaphore:
            started = time.monotonic()
            attempts = 0
            last: ProviderError | None = None
            # Counted over the whole call: a model that keeps answering badly, or rejects this
            # request outright, won't do better on the next round.
            bad_outputs: dict[str, int] = {}
            rejected: set[str] = set()
            for round_no in range(self.max_rounds):
                overloads: dict[str, int] = {}
                for target in self._targets():
                    if self.breaker.is_open(target) or target.model in rejected:
                        continue
                    if bad_outputs.get(target.model, 0) >= MAX_BAD_OUTPUTS_PER_MODEL:
                        continue
                    if overloads.get(target.model, 0) >= OVERLOADS_BEFORE_SKIPPING_MODEL:
                        continue
                    attempts += 1
                    try:
                        raw = await self.provider.generate(
                            target,
                            system=system,
                            prompt=prompt,
                            json_schema=json_schema,
                            max_output_tokens=max_output_tokens,
                            temperature=temperature,
                            timeout=self.timeout,
                            thinking=thinking,
                        )
                        value = schema.model_validate_json(_strip_fences(raw.text))
                    except ValidationError as exc:
                        bad_outputs[target.model] = bad_outputs.get(target.model, 0) + 1
                        last = ProviderError(FailureKind.BAD_OUTPUT, str(exc)[:300])
                        self._log_failure(task, target, last)
                        continue
                    except ProviderError as exc:
                        last = exc
                        self._log_failure(task, target, exc)
                        if exc.kind is FailureKind.BAD_OUTPUT:
                            # Cut off at the token limit, or blocked (safety, recitation).
                            bad_outputs[target.model] = bad_outputs.get(target.model, 0) + 1
                            continue
                        if exc.kind is FailureKind.BAD_REQUEST:
                            # This request is wrong for this model (e.g. a schema feature it
                            # lacks). Other calls may be fine, so only this call skips it.
                            rejected.add(target.model)
                            continue
                        if exc.kind in (FailureKind.OVERLOADED, FailureKind.TIMEOUT):
                            # 503s and stalls come and go per request; one isn't proof the model
                            # is struggling. A second in the same call is: an overloaded model
                            # stalls on every key, so skip it everywhere for a while.
                            overloads[target.model] = overloads.get(target.model, 0) + 1
                            if overloads[target.model] >= OVERLOADS_BEFORE_SKIPPING_MODEL:
                                self.breaker.open_model(
                                    target.model, self.overload_cooloff, exc.kind
                                )
                            await asyncio.sleep(random.uniform(0.5, 2.0))
                            continue
                        self._note(target, exc)
                        if exc.kind in (FailureKind.SERVER, FailureKind.NETWORK):
                            await asyncio.sleep(random.uniform(0.2, 1.5))
                        continue
                    info = CallInfo(
                        task=task,
                        model=target.model,
                        key=target.key,
                        attempts=attempts,
                        fallback_used=target.model != self.models[0],
                        latency_ms=round((time.monotonic() - started) * 1000),
                        tokens_in=raw.tokens_in,
                        tokens_out=raw.tokens_out,
                    )
                    if stats is not None:
                        stats.calls.append(info)
                    log.info(
                        "LLM call ok",
                        extra={
                            "task": task,
                            "model": target.label,
                            "attempts": attempts,
                            "ms": info.latency_ms,
                            "tokens_in": raw.tokens_in,
                            "tokens_out": raw.tokens_out,
                        },
                    )
                    return value

                # Every target failed or is skipped. Wait for the first one to come back, if soon.
                wait = min(self.breaker.reopens_in(t) for t in self._targets())
                if round_no + 1 >= self.max_rounds or wait > MAX_WAIT_FOR_REOPEN_S:
                    break
                log.warning(
                    "All LLM targets busy; waiting", extra={"task": task, "wait_s": round(wait, 1)}
                )
                await asyncio.sleep(wait + random.uniform(0.5, 2.0))

        # When everything is skipped for a long while (daily quotas), say when to come back.
        reopen = min(self.breaker.reopens_in(t) for t in self._targets())
        raise UpstreamError(
            "LLM",
            f"{task}: every model and key failed ({last.kind if last else 'all skipped'})",
            retryable=True,
            retry_after=reopen + 60 if reopen > MAX_WAIT_FOR_REOPEN_S else None,
            details={"last_error": str(last) if last else None, "attempts": attempts},
        )

    def _note(self, target: Target, error: ProviderError) -> None:
        kind = error.kind
        if kind is FailureKind.QUOTA_MINUTE:
            self.breaker.open_pair(target, self.quota_cooloff, kind)
        elif kind is FailureKind.QUOTA_DAY:
            self.breaker.open_pair(target, seconds_until_pacific_midnight(), kind)
        elif kind is FailureKind.NOT_FOUND:
            self.breaker.open_model(target.model, 6 * 3600, kind)
        elif kind is FailureKind.AUTH:
            self.breaker.open_key(target.key, 3600, kind)

    @staticmethod
    def _log_failure(task: str, target: Target, error: ProviderError) -> None:
        log.warning(
            "LLM call failed",
            extra={
                "task": task,
                "model": target.label,
                "kind": str(error.kind),
                "error": error.message[:200],
            },
        )


def _strip_fences(text: str) -> str:
    """Some models wrap JSON in ```json fences even in JSON mode."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else stripped[3:]
        stripped = stripped.rsplit("```", 1)[0]
    return stripped.strip()


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
