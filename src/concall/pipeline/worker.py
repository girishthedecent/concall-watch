"""Workers: claim jobs from the queue and run the matching pipeline step."""

from __future__ import annotations

import asyncio
import logging

from concall.core.errors import PipelineError, UpstreamError
from concall.core.logging import correlation_id
from concall.pipeline import jobs
from concall.pipeline.jobs import ClaimedJob, JobQueue
from concall.pipeline.service import PipelineService

log = logging.getLogger(__name__)

IDLE_POLL_S = 5.0
HEARTBEAT_S = 60.0


class Worker:
    def __init__(self, name: str, queue: JobQueue, service: PipelineService) -> None:
        self.name = name
        self.queue = queue
        self.service = service

    async def run(self) -> None:
        while True:
            try:
                job = await self.queue.claim()
                if job is None:
                    await self.queue.wait_for_work(IDLE_POLL_S)
                    continue
                await self.handle(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                # e.g. "database is locked" past the busy timeout: never let it end the worker.
                log.exception("Worker loop error; continuing", extra={"worker": self.name})
                await asyncio.sleep(IDLE_POLL_S)

    async def _heartbeat(self, job: ClaimedJob) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            try:
                await self.queue.heartbeat(job)
            except Exception:
                log.warning("Heartbeat failed", extra={"job": job.id})

    async def handle(self, job: ClaimedJob) -> None:
        if job.attempts > self.queue.max_attempts:
            # Only a job that never reached fail() gets here: it was interrupted every time
            # (a crash, a restart, a stall past the stale cutoff). Don't run it forever.
            message = "gave up: interrupted on every attempt"
            if await self.queue.fail(job, message, retryable=False) is False:
                await self.service.mark_failed(job.kind, job.ref_id, message)
            return
        token = correlation_id.set(f"job{job.id}")
        # Keeps the claim fresh so a long summary isn't mistaken for a crashed one.
        beat = asyncio.create_task(self._heartbeat(job))
        try:
            log.info(
                "Job started", extra={"kind": job.kind, "ref": job.ref_id, "attempt": job.attempts}
            )
            if job.kind == jobs.PROCESS_FILING:
                await self.service.process_filing(job.ref_id)
            elif job.kind == jobs.SUMMARIZE_CALL:
                await self.service.summarize_call(job.ref_id)
            else:
                raise PipelineError(f"unknown job kind {job.kind}", retryable=False)
        except asyncio.CancelledError:
            # Shutting down: leave the job "running"; it's re-queued once it goes stale.
            raise
        except Exception as exc:
            retryable = (
                getattr(exc, "retryable", True)
                if isinstance(exc, PipelineError | UpstreamError)
                else True
            )
            if not isinstance(exc, PipelineError | UpstreamError):
                log.exception("Job crashed", extra={"kind": job.kind, "ref": job.ref_id})
            message = f"{type(exc).__name__}: {exc}"
            retry_after = getattr(exc, "retry_after", None)
            will_retry = await self.queue.fail(
                job, message, retryable=retryable, retry_after=retry_after
            )
            if will_retry is False:
                await self.service.mark_failed(job.kind, job.ref_id, message)
        else:
            # The step's work is committed. If marking the job done fails, the job goes stale
            # and runs again, which is safe: every step skips work that's already done.
            try:
                await self.queue.complete(job)
                log.info("Job done", extra={"kind": job.kind, "ref": job.ref_id})
            except Exception:
                log.exception("Could not mark job done", extra={"job": job.id})
        finally:
            beat.cancel()
            correlation_id.reset(token)
