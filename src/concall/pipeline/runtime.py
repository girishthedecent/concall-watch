"""Builds every component from Settings and runs the background tasks.

The API process owns one Runtime: watchers + workers run as asyncio tasks next to the web
server, so `concall serve` is the single command that brings the whole pipeline up.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from pathlib import Path
from typing import IO

from sqlalchemy import update

from concall.core.config import Settings
from concall.db.models import Job
from concall.db.session import Database
from concall.ingest.companies import CompanyRegistry
from concall.ingest.factory import IngestClients, Sources, build_clients, build_sources
from concall.pipeline import store
from concall.pipeline.events import EventBus
from concall.pipeline.jobs import JobQueue
from concall.pipeline.service import PipelineService
from concall.pipeline.watcher import Watcher
from concall.pipeline.worker import Worker
from concall.summarize.llm import LlmClient, build_llm_client
from concall.summarize.summarizer import NotesCache, Summarizer

log = logging.getLogger(__name__)


class QueueBusyError(RuntimeError):
    pass


class ProcessLock:
    """Only one process works the job queue: `serve`, or a CLI command that processes jobs.

    Two processes would re-queue each other's running jobs on start, race past the per-company
    locks (they only work inside one process), and publish events the other's WebSocket clients
    never see.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: IO[str] | None = None

    def acquire(self) -> None:
        if self._file is not None:
            return
        try:
            import fcntl
        except ImportError:  # Windows: no advisory locks, run one process at a time
            return
        handle = self.path.open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise QueueBusyError(
                f"another concall process is already running on {self.path.parent}"
            ) from None
        self._file = handle

    def release(self) -> None:
        if self._file is not None:
            self._file.close()  # closing the file drops the lock
            self._file = None


class Runtime:
    def __init__(self, settings: Settings, *, llm: LlmClient | None = None) -> None:
        settings.ensure_dirs()
        self.settings = settings
        self.db = Database(settings.db_url)
        self.registry = CompanyRegistry.load(settings.companies_file)
        self.clients: IngestClients = build_clients(settings)
        self.sources: Sources = build_sources(settings, self.registry, self.clients)
        self.bus = EventBus(self.db)
        self.queue = JobQueue(
            self.db,
            max_attempts=settings.job_max_attempts,
            stale_after=settings.job_stale_after_seconds,
        )
        self.llm = llm or build_llm_client(settings)
        self.summarizer = Summarizer(
            self.llm,
            cache=NotesCache(settings.data_dir / "cache" / "notes"),
            target_tokens=settings.chunk_target_tokens,
            max_tokens=settings.chunk_max_tokens,
            min_score=settings.grounding_min_score,
        )
        self.service = PipelineService(
            self.db, self.queue, self.bus, self.sources.downloader, self.summarizer
        )
        self.watcher = Watcher(settings, self.db, self.registry, self.sources, self.service)
        self.lock = ProcessLock(settings.data_dir / "concall.lock")
        self._tasks: list[asyncio.Task[None]] = []

    async def prepare(self) -> None:
        """Migrate the schema, seed companies, and re-queue work a previous run left mid-flight."""
        from concall.db.migrate import upgrade

        self.lock.acquire()
        await asyncio.to_thread(upgrade, self.settings.db_url)
        async with self.db.session() as session:
            companies = [{k: v for k, v in asdict(c).items()} for c in self.registry]
            await store.upsert_companies(session, companies)
            # We hold the process lock, so anything still "running" was interrupted.
            await session.execute(
                update(Job).where(Job.status == "running").values(status="queued")
            )

    def start(self, *, watch: bool = True, workers: bool = True) -> None:
        if watch:
            for name, poll, interval in self.watcher.loops():
                self._spawn(self.watcher.run(name, poll, interval), f"watch:{name}")
        if workers:
            for i in range(self.settings.worker_concurrency):
                worker = Worker(f"worker-{i + 1}", self.queue, self.service)
                self._spawn(worker.run(), worker.name)
        log.info(
            "Pipeline started",
            extra={
                "feeds": [n for n, _, _ in self.watcher.loops()] if watch else [],
                "workers": self.settings.worker_concurrency if workers else 0,
                "companies": len(self.registry),
            },
        )

    def _spawn(self, coro, name: str) -> None:  # type: ignore[no-untyped-def]
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._task_done)
        self._tasks.append(task)

    @staticmethod
    def _task_done(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception():
            log.error(
                "Background task died", extra={"task": task.get_name()}, exc_info=task.exception()
            )

    @property
    def task_status(self) -> dict[str, str]:
        return {t.get_name(): "running" if not t.done() else "stopped" for t in self._tasks}

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self.clients.close()
        await self.db.dispose()
        self.lock.release()
