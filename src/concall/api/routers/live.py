"""Health, event history and the WebSocket feed.

WebSocket protocol (`/ws`, optional `?since=<event id>`):
  server -> client  {"id", "type", "call_id", "created_at", "data"} for every event, in order.
                   Types: filing.detected, call.awaiting_transcript, call.processing,
                   summary.ready (data.summary = full JSON, data.markdown), call.link_only,
                   call.failed. Plus {"type": "hello", "last_event_id"} on connect.
  client -> server  nothing required; "ping" gets {"type": "pong"}.
Reconnect with `?since=<last id you saw>` to receive everything you missed, then live events.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Annotated, Any

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select, text

from concall.api.deps import RuntimeDep, WsRuntimeDep
from concall.api.schemas import Envelope, ok
from concall.db.models import Event, SourceState

router = APIRouter(tags=["live"])


@router.get("/api/v1/health", response_model=Envelope[dict[str, Any]])
async def health(rt: RuntimeDep) -> Envelope[dict[str, Any]]:
    async with rt.db.session() as session:
        await session.execute(text("SELECT 1"))
        feeds = list(await session.scalars(select(SourceState).order_by(SourceState.name)))
        last_event = await session.scalar(select(func.max(Event.id)))
    jobs = await rt.queue.counts()
    tasks = rt.task_status
    stale_feeds = [f.name for f in feeds if f.consecutive_failures >= 3]
    status = "ok" if not stale_feeds and all(s == "running" for s in tasks.values()) else "degraded"
    return ok(
        {
            "status": status,
            "tasks": tasks,
            "jobs": jobs,
            "feeds": [
                {
                    "name": f.name,
                    "last_success_at": f.last_success_at,
                    "last_attempt_at": f.last_attempt_at,
                    "consecutive_failures": f.consecutive_failures,
                    "last_error": f.last_error,
                }
                for f in feeds
            ],
            "llm": {
                "models": rt.llm.models,
                "keys": rt.llm.key_count,
                "skipped": rt.llm.breaker.snapshot(),
            },
            "websocket_subscribers": rt.bus.subscriber_count,
            "last_event_id": last_event or 0,
        }
    )


@router.get("/api/v1/events", response_model=Envelope[list[dict[str, Any]]])
async def event_history(
    rt: RuntimeDep,
    since: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    latest: bool = False,
) -> Envelope[list[dict[str, Any]]]:
    """Oldest first after `since`; with `latest=true`, the newest `limit` events."""
    return ok([e.as_dict() for e in await rt.bus.history(since, limit, latest=latest)])


async def _replay(websocket: WebSocket, rt: Any, since: int | None) -> int:
    """Send stored events after `since`, then the hello. Returns the last id sent."""
    last = 0
    if since is not None:
        while batch := await rt.bus.history(max(since, last), 500):
            for event in batch:
                await websocket.send_json(event.as_dict())
                last = event.id
    else:
        # Live only: tell the client where the feed stands, so it can reconnect with
        # ?since= that id and miss nothing.
        newest = await rt.bus.history(0, 1, latest=True)
        since = newest[-1].id if newest else 0
    await websocket.send_json({"type": "hello", "last_event_id": last or since})
    return last


@router.websocket("/ws")
async def feed(websocket: WebSocket, rt: WsRuntimeDep, since: int | None = None) -> None:
    await websocket.accept()
    # Subscribe before replaying, so nothing published during the replay falls in a gap;
    # ids already replayed are skipped when they show up live.
    async with rt.bus.subscribe() as queue:
        try:
            last = await _replay(websocket, rt, since)
        except WebSocketDisconnect:
            return  # the client left during the replay

        async def pump() -> None:
            nonlocal last
            while True:
                event = await queue.get()
                if event is None:  # dropped for falling behind: make the client reconnect
                    await websocket.close(code=1013, reason="fell behind; reconnect with ?since=")
                    return
                if event.id > last:
                    await websocket.send_json(event.as_dict())
                    last = event.id

        async def listen() -> None:
            while True:
                message = await websocket.receive_text()
                if message.strip().lower() == "ping":
                    await websocket.send_json({"type": "pong"})

        tasks = [asyncio.create_task(pump()), asyncio.create_task(listen())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except WebSocketDisconnect:
            pass
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                    await task
