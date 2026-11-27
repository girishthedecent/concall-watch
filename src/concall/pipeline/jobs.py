"""A durable job queue in the database.

Work survives restarts: a job is a row, claimed atomically by one worker, retried with
exponential backoff when it fails with a retryable error, and parked as `dead` after too many
attempts (visible in /health). Jobs left `running` by a crashed process are re-queued after
`stale_after` seconds. Enqueueing the same (kind, ref) twice while one is live is a no-op.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from concall.db.models import Job
from concall.db.session import Database

log = logging.getLogger(__name__)

PROCESS_FILING = "process_filing"
SUMMARIZE_CALL = "summarize_call"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    id: int
    kind: str
    ref_id: int
    attempts: int


class JobQueue:
    def __init__(self, db: Database, *, max_attempts: int = 5, stale_after: int = 900) -> None:
        self.db = db
        self.max_attempts = max_attempts
        self.stale_after = stale_after
        self._wakeup = asyncio.Event()

    async def enqueue(
        self, session: AsyncSession, kind: str, ref_id: int, *, delay_s: float = 0
    ) -> None:
        """Adds a job inside the caller's transaction (so it exists iff their write commits)."""
        key = f"{kind}:{ref_id}"
        existing = await session.scalar(select(Job).where(Job.dedupe_key == key))
        run_after = _now() + timedelta(seconds=delay_s)
        if existing is None:
            session.add(Job(kind=kind, ref_id=ref_id, dedupe_key=key, run_after=run_after))
        elif existing.status in ("done", "dead"):
            # The same work is wanted again (e.g. a re-run): revive the row.
            existing.status, existing.attempts, existing.run_after = "queued", 0, run_after
            existing.last_error = None
        elif existing.status == "queued" and existing.run_after > run_after:
            # Asked for again while waiting on a backoff: run it at the sooner time.
            existing.run_after = run_after
        self._wakeup.set()

    async def claim(self) -> ClaimedJob | None:
        async with self.db.session() as session:
            now = _now()
            stale = now - timedelta(seconds=self.stale_after)
            candidate = await session.scalar(
                select(Job)
                .where(
                    or_(
                        and_(Job.status == "queued", Job.run_after <= now),
                        and_(Job.status == "running", Job.locked_at < stale),
                    )
                )
                .order_by(Job.run_after, Job.id)
                .limit(1)
            )
            if candidate is None:
                return None
            # Read the values before the UPDATE: the ORM syncs the loaded row afterwards.
            job_id, kind, ref_id = candidate.id, candidate.kind, candidate.ref_id
            status, attempts = candidate.status, candidate.attempts
            # Compare-and-set, so two workers can never both win the same row.
            result = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == status, Job.attempts == attempts)
                .values(status="running", locked_at=now, attempts=attempts + 1)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                return None
            return ClaimedJob(job_id, kind, ref_id, attempts + 1)

    def _owned(self, job: ClaimedJob):  # type: ignore[no-untyped-def]
        # Only the worker that holds the claim may finish the job. If the job went stale and
        # another worker re-claimed it, attempts moved on and these updates match nothing.
        return (Job.id == job.id, Job.status == "running", Job.attempts == job.attempts)

    async def heartbeat(self, job: ClaimedJob) -> None:
        async with self.db.session() as session:
            await session.execute(update(Job).where(*self._owned(job)).values(locked_at=_now()))

    async def complete(self, job: ClaimedJob) -> bool:
        async with self.db.session() as session:
            result = await session.execute(
                update(Job)
                .where(*self._owned(job))
                .values(status="done", locked_at=None, last_error=None)
            )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def fail(
        self, job: ClaimedJob, error: str, *, retryable: bool, retry_after: float | None = None
    ) -> bool | None:
        """Records a failure. True: will be retried; False: parked as dead; None: we no
        longer own the job (another worker has it), so nothing was recorded."""
        attempts = job.attempts
        if retryable and retry_after is not None:
            # Waiting out a known outage (quota reset) isn't a real attempt.
            retry, delay, attempts = True, min(retry_after, 86_400.0), job.attempts - 1
        else:
            retry = retryable and job.attempts < self.max_attempts
            # 30s, 2m, 8m, 32m... with jitter, capped at 2h.
            delay = min(7200.0, 30 * 4 ** (job.attempts - 1)) * random.uniform(0.8, 1.2)
        async with self.db.session() as session:
            result = await session.execute(
                update(Job)
                .where(*self._owned(job))
                .values(
                    status="queued" if retry else "dead",
                    locked_at=None,
                    attempts=attempts,
                    last_error=error[:2000],
                    run_after=_now() + timedelta(seconds=delay) if retry else _now(),
                )
            )
        if not result.rowcount:  # type: ignore[attr-defined]
            log.warning("Job outcome ignored: claim lost", extra={"job": job.id})
            return None
        log.warning(
            "Job failed",
            extra={
                "job": job.id,
                "kind": job.kind,
                "ref": job.ref_id,
                "attempt": job.attempts,
                "retry_in_s": round(delay) if retry else None,
                "error": error[:200],
            },
        )
        return retry

    async def wait_for_work(self, timeout: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout)
        self._wakeup.clear()

    def notify(self) -> None:
        self._wakeup.set()

    async def next_run_at(self) -> datetime | None:
        """When the earliest queued job becomes due (None when nothing is queued)."""
        async with self.db.session() as session:
            return await session.scalar(
                select(func.min(Job.run_after)).where(Job.status == "queued")
            )

    async def counts(self) -> dict[str, int]:
        async with self.db.session() as session:
            rows = await session.execute(select(Job.status, func.count()).group_by(Job.status))
            return {status: count for status, count in rows.all()}
