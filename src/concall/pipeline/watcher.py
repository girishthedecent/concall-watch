"""Watchers: long-running loops that poll the exchange feeds and record what they find.

  nse_rss  the whole-market RSS, every minute (conditional GET: unchanged feed = 304, ~free)
  nse_api  per-company NSE API over the last `lookback_days`, catches anything the RSS missed
  bse      per-company BSE API over the last `lookback_days`

A loop that keeps failing backs off (up to 8x its interval) and its health is stored in
`source_state`, which /health reports. One feed failing never stops the others.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

from concall.core.config import Settings
from concall.core.logging import correlation_id
from concall.db.session import Database
from concall.domain.models import Announcement
from concall.domain.periods import now_ist
from concall.ingest.companies import CompanyRegistry
from concall.ingest.factory import Sources
from concall.pipeline import store
from concall.pipeline.service import PipelineService

log = logging.getLogger(__name__)


class Watcher:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        registry: CompanyRegistry,
        sources: Sources,
        service: PipelineService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.registry = registry
        self.sources = sources
        self.service = service

    def loops(self) -> list[tuple[str, Callable[[], Awaitable[None]], int]]:
        s = self.settings
        loops: list[tuple[str, Callable[[], Awaitable[None]], int]] = []
        if self.sources.rss:
            loops.append(("nse_rss", self.poll_rss, s.rss_poll_seconds))
        if self.sources.nse_api:
            loops.append(("nse_api", self.poll_nse_api, s.nse_api_poll_seconds))
        if self.sources.bse:
            loops.append(("bse", self.poll_bse, s.bse_poll_seconds))
        return loops

    async def run(self, name: str, poll: Callable[[], Awaitable[None]], interval: int) -> None:
        # Stagger the first runs so all feeds don't fire in the same second at startup.
        await asyncio.sleep(random.uniform(0, 3))
        failures = 0
        while True:
            token = correlation_id.set(f"{name}-{datetime.now(UTC):%H%M%S}")
            try:
                await poll()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                log.exception("Watcher run failed", extra={"source": name, "failures": failures})
                await self._mark(name, ok=False, error=f"{type(exc).__name__}: {exc}")
            finally:
                correlation_id.reset(token)
            delay = interval * min(2**failures, 8) if failures else interval
            await asyncio.sleep(delay * random.uniform(0.9, 1.1))

    async def poll_rss(self) -> None:
        assert self.sources.rss is not None
        async with self.db.session() as session:
            state = await store.source_state(session, "nse_rss")
            etag, modified = state.etag, state.last_modified
        poll = await self.sources.rss.poll(etag, modified)
        if not poll.not_modified:
            await self._record("nse_rss", poll.announcements)
        async with self.db.session() as session:
            state = await store.source_state(session, "nse_rss")
            state.etag, state.last_modified = poll.etag, poll.last_modified
        await self._mark("nse_rss", ok=True)

    async def poll_nse_api(
        self, start: date | None = None, end: date | None = None, only: str | None = None
    ) -> None:
        assert self.sources.nse_api is not None
        start, end = self._window(start, end)
        for company in self._companies(only):
            name = f"nse_api:{company.nse_symbol}"
            try:
                found = await self.sources.nse_api.fetch(company, start, end)
            except Exception as exc:
                await self._mark(name, ok=False, error=str(exc))
                log.warning(
                    "NSE API poll failed", extra={"symbol": company.nse_symbol, "error": str(exc)}
                )
                continue
            await self._record(name, found)
            await self._mark(name, ok=True)

    async def poll_bse(
        self, start: date | None = None, end: date | None = None, only: str | None = None
    ) -> None:
        assert self.sources.bse is not None
        start, end = self._window(start, end)
        for company in self._companies(only):
            if not company.bse_code:
                continue
            name = f"bse:{company.bse_code}"
            try:
                found = await self.sources.bse.fetch(company, start, end)
            except Exception as exc:
                await self._mark(name, ok=False, error=str(exc))
                log.warning(
                    "BSE poll failed", extra={"symbol": company.nse_symbol, "error": str(exc)}
                )
                continue
            await self._record(name, found)
            await self._mark(name, ok=True)

    async def backfill(self, symbol: str, start: date, end: date) -> dict[str, int]:
        """Pull a company's concall filings for any past window, on demand."""
        company = self.registry.by_symbol(symbol)
        if company is None:
            raise KeyError(symbol)
        before = await self._filing_count()
        if self.sources.nse_api:
            await self.poll_nse_api(start, end, only=company.nse_symbol)
        if self.sources.bse:
            await self.poll_bse(start, end, only=company.nse_symbol)
        return {"new_filings": await self._filing_count() - before}

    def _window(self, start: date | None, end: date | None) -> tuple[date, date]:
        today = now_ist().date()
        return start or today - timedelta(days=self.settings.lookback_days), end or today

    def _companies(self, only: str | None):  # type: ignore[no-untyped-def]
        return [c for c in self.registry if only is None or c.nse_symbol == only]

    async def _record(self, source: str, found: list[Announcement]) -> None:
        if found:
            result = await self.service.record(found)
            if result.new:
                log.info(
                    "New filings",
                    extra={"source": source, "new": result.new, "transcripts": result.transcripts},
                )

    async def _mark(self, name: str, *, ok: bool, error: str | None = None) -> None:
        async with self.db.session() as session:
            state = await store.source_state(session, name)
            now = datetime.now(UTC)
            state.last_attempt_at = now
            if ok:
                state.last_success_at, state.last_error, state.consecutive_failures = now, None, 0
            else:
                state.last_error = (error or "")[:1000]
                state.consecutive_failures = (state.consecutive_failures or 0) + 1

    async def _filing_count(self) -> int:
        from sqlalchemy import func, select

        from concall.db.models import Filing

        async with self.db.session() as session:
            return int(await session.scalar(select(func.count()).select_from(Filing)) or 0)
