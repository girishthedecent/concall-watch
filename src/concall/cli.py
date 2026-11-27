"""Command line.

concall serve                      the whole pipeline: watchers + workers + API/UI + WebSocket
concall backfill SYMBOL|--all      pull past filings for companies and process them now
concall run-once                   poll every feed once, process what's new, exit (cron-able)
concall summarize-pdf FILE         extract + summarise one local PDF (no database)
concall retry-failed               re-run jobs that gave up (after a fix or an outage)
concall export-samples DIR         write transcript.txt / summary.json / summary.md per call
concall listen                     a sample downstream consumer of the WebSocket feed
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from concall.core.config import get_settings
from concall.core.logging import setup_logging

if TYPE_CHECKING:
    from concall.pipeline.runtime import Runtime

log = logging.getLogger("concall")


def _date(value: str) -> date:
    return date.fromisoformat(value)


async def _drain(runtime: Runtime, timeout_s: float) -> None:
    """Run jobs until none is due before the timeout. Later ones stay queued for `serve`."""
    from concall.pipeline.worker import Worker

    worker = Worker("cli", runtime.queue, runtime.service)
    deadline = datetime.now(UTC) + timedelta(seconds=timeout_s)
    while datetime.now(UTC) < deadline:
        job = await runtime.queue.claim()
        if job is not None:
            await worker.handle(job)
            continue
        due = await runtime.queue.next_run_at()
        if due is None or due > deadline:
            left = (await runtime.queue.counts()).get("queued", 0)
            if left:
                log.info("Jobs left waiting on a backoff", extra={"jobs": left})
            return
        await asyncio.sleep(min(30.0, max(1.0, (due - datetime.now(UTC)).total_seconds())))


async def _backfill(args: argparse.Namespace) -> int:
    from concall.pipeline.runtime import QueueBusyError, Runtime

    settings = get_settings()
    runtime = Runtime(settings)
    end = args.to or date.today()
    start = args.since or end - timedelta(days=60)
    symbols = (
        [c.nse_symbol for c in runtime.registry] if args.all else [s.upper() for s in args.symbols]
    )
    try:
        try:
            await runtime.prepare()
        except QueueBusyError:
            # `serve` is running: let it record the filings, so its own workers process them
            # and its WebSocket clients see the events.
            return await _backfill_via_server(settings.port, symbols, start, end)
        for symbol in symbols:
            result = await runtime.watcher.backfill(symbol, start, end)
            log.info("Backfill", extra={"symbol": symbol, **result})
        if not args.no_process:
            await _drain(runtime, args.timeout)
    finally:
        await runtime.stop()
    return 0


async def _backfill_via_server(port: int, symbols: list[str], start: date, end: date) -> int:
    import httpx

    log.info("Server is running; backfilling through its API", extra={"port": port})
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=600) as client:
        for symbol in symbols:
            try:
                resp = await client.post(
                    f"/api/v1/companies/{symbol}/backfill",
                    json={"start": start.isoformat(), "end": end.isoformat()},
                )
            except httpx.HTTPError as exc:
                log.error("Server not reachable", extra={"error": str(exc)})
                return 1
            body = resp.json()
            if not body.get("success"):
                log.error("Backfill failed", extra={"symbol": symbol, "error": body.get("message")})
                continue
            log.info("Backfill", extra={"symbol": symbol, **body["data"]})
    return 0


async def _run_once(args: argparse.Namespace) -> int:
    from concall.pipeline.runtime import Runtime

    runtime = Runtime(get_settings())
    try:
        await runtime.prepare()
        for name, poll, _ in runtime.watcher.loops():
            try:
                await poll()
            except Exception:
                log.exception("Feed failed", extra={"feed": name})
        await _drain(runtime, args.timeout)
    finally:
        await runtime.stop()
    return 0


def _write_outputs(out: Path, transcript: str, summary: str, markdown: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "transcript.txt").write_text(transcript, "utf-8")
    (out / "summary.json").write_text(summary, "utf-8")
    (out / "summary.md").write_text(markdown, "utf-8")


async def _summarize_pdf(args: argparse.Namespace) -> int:
    from concall.extract.pdf import extract_pdf
    from concall.summarize.llm import build_llm_client
    from concall.summarize.summarizer import CallMeta, Summarizer, summary_json

    settings = get_settings()
    transcript = await asyncio.to_thread(extract_pdf, Path(args.pdf))
    if not transcript.looks_like_transcript:
        log.error(
            "This PDF does not look like a call transcript", extra={"warnings": transcript.warnings}
        )
        return 2
    summarizer = Summarizer(
        build_llm_client(settings),
        target_tokens=settings.chunk_target_tokens,
        max_tokens=settings.chunk_max_tokens,
        min_score=settings.grounding_min_score,
    )
    result = await summarizer.summarize(
        transcript,
        CallMeta(
            company=args.company or transcript.company_hint or "Unknown company",
            quarter=transcript.quarter,
            call_date=transcript.call_date.isoformat() if transcript.call_date else None,
        ),
    )
    if args.out:
        _write_outputs(
            Path(args.out), transcript.text, summary_json(result.summary), result.markdown
        )
        log.info("Wrote summary", extra={"dir": args.out})
    else:
        sys.stdout.write(result.markdown)
    return 0


async def _retry_failed(args: argparse.Namespace) -> int:
    """Give jobs that gave up (dead) a fresh set of attempts, then process them."""
    from sqlalchemy import update

    from concall.db.models import Call, Filing, Job
    from concall.domain.models import CallStatus
    from concall.pipeline.runtime import Runtime

    runtime = Runtime(get_settings())
    try:
        await runtime.prepare()
        async with runtime.db.session() as session:
            revived = await session.execute(
                update(Job)
                .where(Job.status == "dead")
                .values(status="queued", attempts=0, last_error=None)
            )
            await session.execute(
                update(Filing).where(Filing.outcome == "failed").values(outcome="pending")
            )
            await session.execute(
                update(Call)
                .where(Call.status == CallStatus.FAILED)
                .values(status=CallStatus.QUEUED, error=None)
            )
        log.info("Revived dead jobs", extra={"jobs": revived.rowcount})  # type: ignore[attr-defined]
        await _drain(runtime, args.timeout)
    finally:
        await runtime.stop()
    return 0


async def _export(args: argparse.Namespace) -> int:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from concall.db.models import Call
    from concall.db.session import Database
    from concall.domain.models import CallStatus

    settings = get_settings()
    db = Database(settings.db_url)
    root = Path(args.dir)
    written = 0
    async with db.session() as session:
        calls = await session.scalars(
            select(Call).options(selectinload(Call.company)).where(Call.status == CallStatus.READY)
        )
        for call in calls:
            folder = root / call.company.nse_symbol.replace("&", "and")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "transcript.txt").write_text(call.transcript_text or "", "utf-8")
            (folder / "summary.json").write_text(
                json.dumps(call.summary, ensure_ascii=False, indent=2) + "\n", "utf-8"
            )
            (folder / "summary.md").write_text(call.summary_md or "", "utf-8")
            written += 1
    await db.dispose()
    log.info("Exported samples", extra={"calls": written, "dir": str(root)})
    return 0


async def _listen(args: argparse.Namespace) -> int:
    import websockets

    last_id: int | None = args.since
    while True:
        # Reconnect from the last event seen, so nothing published in between is missed.
        url = args.url + (f"?since={last_id}" if last_id is not None else "")
        try:
            async with websockets.connect(url) as ws:
                async for raw in ws:
                    event = json.loads(raw)
                    if event.get("type") == "hello":
                        if last_id is None:
                            last_id = event.get("last_event_id")
                        continue
                    if event.get("type") == "pong":
                        continue
                    last_id = event["id"]
                    _print_event(event)
        except (OSError, websockets.ConnectionClosed) as exc:
            print(f"(disconnected: {exc}; reconnecting)", flush=True)
        await asyncio.sleep(2)


def _print_event(event: dict[str, Any]) -> None:
    if event["type"] == "summary.ready":
        data = event["data"]
        print(f"\n[{event['id']}] SUMMARY {data['company']} {data['quarter']}", flush=True)
        for point in data["summary"]["tldr"]:
            print(f"   - {point['text']}", flush=True)
    else:
        detail = json.dumps(event.get("data", event))[:160]
        print(f"[{event['id']}] {event['type']}: {detail}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="concall", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="run watchers, workers, API, UI and WebSocket")

    bf = sub.add_parser("backfill", help="pull and process past filings")
    bf.add_argument("symbols", nargs="*")
    bf.add_argument("--all", action="store_true", help="every company in companies.yaml")
    bf.add_argument("--since", type=_date, help="start date (default: 60 days ago)")
    bf.add_argument("--to", type=_date, help="end date (default: today)")
    bf.add_argument("--no-process", action="store_true", help="only record filings, don't process")
    bf.add_argument("--timeout", type=float, default=3600)

    ro = sub.add_parser("run-once", help="poll every feed once and process new filings")
    ro.add_argument("--timeout", type=float, default=1800)

    sp = sub.add_parser("summarize-pdf", help="summarise a local transcript PDF")
    sp.add_argument("pdf")
    sp.add_argument("--company")
    sp.add_argument("--out", help="directory for transcript.txt / summary.json / summary.md")

    rf = sub.add_parser("retry-failed", help="re-run jobs that gave up, e.g. after a fix")
    rf.add_argument("--timeout", type=float, default=1800)

    ex = sub.add_parser("export-samples", help="write sample outputs for every summarised call")
    ex.add_argument("dir", nargs="?", default="samples")

    li = sub.add_parser("listen", help="print the live WebSocket feed")
    li.add_argument("--url", default="ws://localhost:8000/ws")
    li.add_argument("--since", type=int)

    args = parser.parse_args(argv)
    settings = get_settings()
    settings.ensure_dirs()
    setup_logging(settings.log_level, settings.log_json, settings.logs_dir)

    command = args.command or "serve"
    if command == "serve":
        import uvicorn

        from concall.api.app import create_app

        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_config=None,
            ws_ping_interval=20,
            ws_ping_timeout=20,
        )
        return 0
    if command == "backfill" and not args.all and not args.symbols:
        parser.error("give one or more symbols, or --all")
    handlers = {
        "backfill": _backfill,
        "run-once": _run_once,
        "summarize-pdf": _summarize_pdf,
        "export-samples": _export,
        "retry-failed": _retry_failed,
        "listen": _listen,
    }
    from concall.pipeline.runtime import QueueBusyError

    try:
        return asyncio.run(handlers[command](args))
    except QueueBusyError as exc:
        log.error(f"{exc}. Stop `concall serve` first (backfill also works while it runs).")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
