"""Event bus: every state change is stored, then pushed to live subscribers.

An event is written in the same transaction as the change it reports (`add`), and pushed to
subscribers only after that commits (`deliver`). So a stored state change always has its stored
event, and a WebSocket client that disconnects (or connects late) can ask for `?since=<last id>`
and replay what it missed.
In-process fan-out is enough for one instance; with several instances this becomes Redis
pub/sub or Postgres LISTEN/NOTIFY behind the same `publish`/`subscribe` interface.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from concall.db.models import Event
from concall.db.session import Database

log = logging.getLogger(__name__)

# Event types downstream services can rely on.
FILING_DETECTED = "filing.detected"
CALL_AWAITING_TRANSCRIPT = "call.awaiting_transcript"
CALL_PROCESSING = "call.processing"
SUMMARY_READY = "summary.ready"
CALL_LINK_ONLY = "call.link_only"
CALL_FAILED = "call.failed"


@dataclass(frozen=True, slots=True)
class EventMessage:
    id: int
    type: str
    call_id: int | None
    payload: dict[str, Any]
    created_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "call_id": self.call_id,
            "created_at": self.created_at.isoformat(),
            "data": self.payload,
        }


def _message(row: Event) -> EventMessage:
    return EventMessage(row.id, row.type, row.call_id, row.payload, row.created_at)


class EventBus:
    def __init__(self, db: Database, queue_size: int = 256) -> None:
        self.db = db
        self.queue_size = queue_size
        self._subscribers: set[asyncio.Queue[EventMessage | None]] = set()

    @staticmethod
    def add(
        session: AsyncSession, type_: str, payload: dict[str, Any], call_id: int | None = None
    ) -> Event:
        """Stage an event in the caller's transaction. `deliver` it after the commit."""
        row = Event(type=type_, call_id=call_id, payload=payload, created_at=datetime.now(UTC))
        session.add(row)
        return row

    def deliver(self, *rows: Event) -> None:
        """Push committed events to live subscribers."""
        for row in rows:
            self._fan_out(_message(row))

    async def publish(
        self, type_: str, payload: dict[str, Any], call_id: int | None = None
    ) -> EventMessage:
        """Store and push an event that isn't tied to another write."""
        # Shielded: a caller cancelled mid-write (shutdown, client gone) must not abandon the
        # DB connection half-way; the short write always completes and releases it.
        message = await asyncio.shield(self._store(type_, payload, call_id))
        self._fan_out(message)
        return message

    def _fan_out(self, message: EventMessage) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # A subscriber this far behind is stuck; drop it rather than grow memory. The
                # None tells it to close, so its client reconnects with ?since= and replays.
                self._subscribers.discard(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
                log.warning("Dropped a slow event subscriber")
        log.info(
            "Event published",
            extra={"event": message.type, "event_id": message.id, "call_id": message.call_id},
        )

    async def _store(
        self, type_: str, payload: dict[str, Any], call_id: int | None
    ) -> EventMessage:
        async with self.db.session() as session:
            row = self.add(session, type_, payload, call_id)
            await session.flush()
            return _message(row)

    async def history(
        self, since: int = 0, limit: int = 500, *, latest: bool = False
    ) -> list[EventMessage]:
        """Events after `since`, oldest first; `latest` gives the newest `limit` instead."""
        return await asyncio.shield(self._history(since, limit, latest))

    async def _history(self, since: int, limit: int, latest: bool) -> list[EventMessage]:
        order = Event.id.desc() if latest else Event.id
        async with self.db.session() as session:
            rows = await session.scalars(
                select(Event).where(Event.id > since).order_by(order).limit(limit)
            )
            messages = [_message(r) for r in rows]
        return messages[::-1] if latest else messages

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[EventMessage | None]]:
        queue: asyncio.Queue[EventMessage | None] = asyncio.Queue(self.queue_size)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
