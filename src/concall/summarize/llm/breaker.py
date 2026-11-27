"""Circuit breaker for model/key pairs.

Free tiers fail in different shapes, and each shape says what to skip:
  429 per-minute quota  -> that key, for that model, for about a minute
  429 per-day quota     -> that key, for that model, until the quota resets (midnight Pacific)
  503 / timeout, twice  -> that model on *every* key (it's Google's capacity, not our quota)
  404 model not found   -> that model, for six hours
  401/403 bad key       -> that key, for every model
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")


def seconds_until_pacific_midnight(now: float | None = None) -> float:
    current = datetime.fromtimestamp(now or time.time(), PACIFIC)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    # Subtract timestamps, not wall clocks: on DST change days the two differ by an hour.
    return midnight.timestamp() - current.timestamp()


@dataclass(frozen=True, slots=True)
class Target:
    model: str
    key: int  # index into the configured key list

    @property
    def label(self) -> str:
        return f"{self.model}#{self.key + 1}"


class CircuitBreaker:
    def __init__(self) -> None:
        self._pair: dict[tuple[str, int], float] = {}
        self._model: dict[str, float] = {}
        self._key: dict[int, float] = {}

    def open_pair(self, target: Target, seconds: float, reason: str) -> None:
        self._open(self._pair, (target.model, target.key), seconds, reason, target.label)

    def open_model(self, model: str, seconds: float, reason: str) -> None:
        self._open(self._model, model, seconds, reason, model)

    def open_key(self, key: int, seconds: float, reason: str) -> None:
        self._open(self._key, key, seconds, reason, f"key#{key + 1}")

    def _open(self, table: dict, name: object, seconds: float, reason: str, label: str) -> None:  # type: ignore[type-arg]
        until = time.monotonic() + seconds
        table[name] = max(table.get(name, 0.0), until)
        log.warning("Skipping %s for %.0fs", label, seconds, extra={"reason": reason})

    def reopens_in(self, target: Target) -> float:
        """Seconds until `target` may be tried again (0 when it's available now)."""
        now = time.monotonic()
        until = max(
            self._pair.get((target.model, target.key), 0.0),
            self._model.get(target.model, 0.0),
            self._key.get(target.key, 0.0),
        )
        return max(0.0, until - now)

    def is_open(self, target: Target) -> bool:
        return self.reopens_in(target) > 0

    def snapshot(self) -> list[dict[str, object]]:
        now = time.monotonic()
        rows: list[dict[str, object]] = []
        for (model, key), until in self._pair.items():
            if until > now:
                rows.append(
                    {
                        "scope": "model+key",
                        "name": f"{model}#{key + 1}",
                        "seconds_left": round(until - now),
                    }
                )
        for model, until in self._model.items():
            if until > now:
                rows.append({"scope": "model", "name": model, "seconds_left": round(until - now)})
        for key, until in self._key.items():
            if until > now:
                rows.append(
                    {"scope": "key", "name": f"key#{key + 1}", "seconds_left": round(until - now)}
                )
        return rows
