# Concall pipeline

A real-time service that watches NSE and BSE for earnings-call transcripts, extracts them from
the filed PDFs, turns each into a structured summary in which **every point is backed by a
verbatim quote from the transcript**, and streams the result to a web UI and to any service
subscribed to its WebSocket.

```
 ┌──────────── 1. WATCH & INGEST ─────────────┐   ┌─── 2. EXTRACT ───┐   ┌────── 3. SUMMARIZE ──────┐   ┌─ 4. SERVE ─┐
 NSE RSS (whole market, 60s, conditional GET) ─┐                         chunk by speaker turns
 NSE API (per company, 10 min reconcile)      ─┼─► classify ─► filings ─► download ─► PDF to turns ─► map: notes + quotes (Gemini)
 BSE API (per company, 5 min)                 ─┘   (+XBRL)     dedup       (sha256)    clean, speakers  ground: quotes aligned, numbers checked
                                                                job queue   cover letter  Q&A, call date   reduce: summary citing note ids    ─► SQLite ─► events ─► WebSocket /ws
                                                                (durable)   follow link                    verify: citations + numbers                         └─► UI + REST
```

Tracked companies (`companies.yaml`): HDFC Bank, ICICI Bank (banking) · Infosys, TCS (IT) ·
Maruti Suzuki, Mahindra & Mahindra, Bajaj Auto (auto) · Sun Pharma, Dr. Reddy's (pharma).

---

## Run it

### Prerequisites

| What | Needed for | How to get it |
|---|---|---|
| [uv](https://docs.astral.sh/uv/) | running locally | `curl -LsSf https://astral.sh/uv/install.sh \| sh` (macOS/Linux) or `pip install uv` |
| Python 3.12 | running locally | nothing to do: uv downloads it if it's missing (`.python-version`) |
| A Gemini API key | summaries | free at <https://aistudio.google.com/apikey>; several keys (from different projects) give more free quota |
| Docker (optional) | running without uv | Docker with Compose v2; replaces uv and Python |
| Tesseract (optional) | scanned PDFs only | `sudo apt install tesseract-ocr` / `brew install tesseract`; without it, scanned pages are reported instead of read |

Port 8000 must be free (or set `PORT` in `.env`).

### Start

```bash
cp .env.example .env          # put your Gemini key(s) in GEMINI_API_KEYS (comma-separated)
uv sync
uv run concall serve          # the one command: watchers + workers + UI + WebSocket
# or: make up
# or, with only Docker installed: docker compose up
#   (pulls the official uv image, installs the locked dependencies, runs the same command;
#    nothing is built. Backfill there: docker compose exec concall uv run --no-sync concall backfill --all --since 2026-10-01)
```

Open <http://localhost:8000> for the UI, <http://localhost:8000/docs> for the API.
On start it migrates the database, seeds the companies and begins polling. Transcripts filed
from then on are picked up within about a minute.

The latest quarter's transcripts were filed before you started the service. To pull them in now:

```bash
uv run concall backfill --all --since 2026-10-01     # or one company: concall backfill TCS
uv run concall export-samples samples                # writes samples/<SYMBOL>/...
```

Backfill works with or without the server running. If `serve` is up, the command hands the
work to it through the API, so the server's own workers process the filings and its WebSocket
clients see the events.

Other commands, for when the server isn't running: `concall run-once` (one poll + process,
for cron) and `concall retry-failed` (re-run jobs that gave up, after a fix or an outage). Only
one process works the job queue at a time; a second one is refused with a clear message. Also
`concall summarize-pdf FILE --out DIR` (any local transcript, no database) and `concall listen`
(a sample downstream consumer that prints the live feed and resumes from the last event it saw). `make test`, `make lint` (ruff + mypy strict).

### Consuming the feed

```bash
websocat ws://localhost:8000/ws?since=0     # or: uv run concall listen
```

Every message is `{"id", "type", "call_id", "created_at", "data"}`. Types:
`filing.detected`, `call.awaiting_transcript`, `call.processing`, `summary.ready`
(`data.summary` is the full JSON, `data.markdown` the rendered note), `call.link_only`,
`call.failed`. Events are stored before they're pushed, so a client that reconnects with
`?since=<last id>` gets everything it missed, then live events.

REST (all responses are `{"success": true, "data": …}`, errors `{"success": false, "message",
"code", "correlation_id"}`):

| | |
|---|---|
| `GET /api/v1/companies` | tracked companies with their latest call |
| `GET /api/v1/calls?symbol=&status=` | calls, newest first |
| `GET /api/v1/calls/{id}` | one call: status, filings on each exchange, summary |
| `GET /api/v1/calls/{id}/summary.json` · `summary.md` · `transcript.txt` | the documents |
| `POST /api/v1/companies/{symbol}/backfill` `{"start": "2026-07-01"}` | pull a past window |
| `POST /api/v1/calls/{id}/resummarize` | re-run the summary (e.g. after a prompt change) |
| `GET /api/v1/events?since=` | event history |
| `GET /api/v1/health` | feeds (last success, failures), job queue, LLM keys/models being skipped |

---

## How it works, and why

### 1. Watch & ingest: finding transcripts among hundreds of filings

**What the exchanges actually expose (probed on 26 Nov 2026):**

- **NSE publishes an official RSS feed** of every announcement
  (`nsearchives.nseindia.com/content/RSS/Online_announcements.xml`, about 700 items/day,
  refreshed every 5 min). It is the cheapest real-time trigger: one request covers the whole
  market. It supports `ETag`/`If-Modified-Since`, so polling it every minute is a 304 with no
  body most of the time.
- **The XBRL is in that feed too.** Each concall disclosure has a twin XBRL item whose
  `PurposeOfDisclosure` is literally `"Transcripts - earnings or quarterly calls"`, with
  `DateOfCallForTranscripts…`, symbol, ISIN, scrip code and `WeblinkOfTranscripts`. When
  present this is the authoritative classifier and supplies the call date.
- **NSE's JSON API moved:** `www.nseindia.com/api/...` now 301s to `www.nseindia.in/api/...`,
  which answers plain requests (no cookie dance). It is used per company to reconcile anything
  the 24-hour RSS window missed, and for backfill.
- **BSE's API sits behind Akamai Bot Manager**, which rejects any non-browser TLS handshake
  with 403 no matter what headers you send. The BSE client uses `curl_cffi` to present a
  Chrome TLS fingerprint, keeps a session, and starts a fresh one when it gets a 403.

**Classification** (`ingest/classifier.py`) is ordered rules over headline, category and file
name, tested against 35+ real filing titles. It rejects "schedule of meet", audio-recording
links, presentations, cancellations and post-meet notes. It accepts transcripts filed under
odd categories: Infosys filed its transcript under "Updates". Precision matters more than
recall here, because the PDF itself is checked afterwards: a "transcript" that turns out to be a
one-page letter is caught at extraction.

**Robustness:**
- One shared per-host pacer keeps at least 2.5 s between requests to an exchange.
- Retries use full jitter and honour `Retry-After`.
- Downloads have a size cap and a PDF magic-byte check.
- A failing feed backs off up to 8x its interval without affecting the others.
- Feed health is persisted and shown in `/health`.

**De-duplication**, in layers from cheapest to most general:
1. **Same exchange item**: unique `(exchange, exchange_ref)`. Re-polling is idempotent. On NSE
   the reference is the attachment's file name: the RSS links `nseindia.com` and the API
   `nseindia.in`, and only the API has a `seq_id`, but the file name is the same on both.
2. **Same file**: downloads are content-addressed by sha256. HDFC Bank's transcript is
   byte-identical on NSE and BSE (479,989 bytes), so the second filing is linked as a duplicate
   without being extracted.
3. **Same call**: `(company, call_date)`. This catches different PDFs of the same call (the
   company's website copy vs the exchange copy). When XBRL states the call date, the
   duplicate is caught before downloading anything.

**Messy real-world cases handled:**
- *Audio first, transcript days later.* SEBI requires the recording within 24 h and the
  transcript within 5 working days, so the recording usually arrives first. An audio filing opens
  a call in `awaiting_transcript`, shown in the UI and the feed. The transcript, when it
  arrives, attaches to that same call.
- *Cover letter instead of a transcript.* Dr. Reddy's and Maruti filed a one-page letter.
  The extractor flags it (no conversation) and the pipeline follows the PDF's hyperlinks / XBRL
  link. Dr. Reddy's leads to the full transcript on its website, which is then processed.
  Maruti's link is only an investor-relations page, so the call is marked `link_only` with
  that link instead of guessing.
- *Two calls in one PDF.* ICICI and Infosys bundle their media call with the earnings call.
  The extractor keeps the earnings call and records a warning.

### 2. Extract: PDF to clean, speaker-attributed text

PyMuPDF (`extract/`, ~0.02–0.25 s per PDF):
- Blocks are read in reading order, with a gutter heuristic for two-column pages.
- Hyperlinks are kept.
- Lines repeating on 40% or more of pages near the top/bottom are dropped as headers/footers, as are
  page numbers, digital-signature stamps and the exchange cover letter.
- Speaker turns handle both `Name:` and the bare-name-on-its-own-line format.
- Roles (moderator / management / analyst) come from participant lists. Analysts' firms come
  from the moderator's *"next question is from the line of X from Y"*.
- Q&A begins at the moderator's hand-off.
- Call date and quarter are read from the text (XBRL wins when present).
- Pages with no text layer are OCR'd with Tesseract when it's installed (`apt install
  tesseract-ocr`), and listed in a warning otherwise.

Checked on 11 real PDFs (all 9 companies plus Greenleaf, a bare-name-format transcript), with
no leftover headers, footers or page numbers. For example, HDFC Bank gives 76 turns: 4
management, 8 analysts with firms, call date 17 Oct, Q2 FY27.

### 3. Summarize: the code checks what the model says

The prompt asks for faithful output, but the code decides what is actually supported:

1. **Chunk** the transcript (about 6k tokens, split only between speaker turns, prepared
   remarks and Q&A never mixed). Gemini could take a whole transcript in one call, but
   extraction from one long prompt skims the middle, and small chunks give each quote a small,
   known span of text to be checked against.
2. **Map** (parallel, one call per chunk): extract typed notes (metric / guidance / segment /
   commentary / risk), Q&A pairs and tone signals. Each note must carry a quote copied from the
   excerpt.
3. **Ground** (deterministic, no LLM):
   - Each quote is fuzzy-aligned to the chunk (rapidfuzz, score 88 or higher). Below that the note is treated
     as invented and **dropped**. Above it, the model's quote is **replaced by the exact source
     span**, so published quotes are always verbatim.
   - The **speaker is taken from the transcript turn** the span sits in, not from the model.
   - **Every number** in a note must appear near its quote. "NIM 3.6%" whose evidence never
     says 3.6 is dropped.
   - Q&A pairs need a question from an analyst and an answer from someone else.
4. **Reduce** (one call): the model sees only the *verified notes* (not the transcript) and
   writes the summary, citing note ids for every point.
5. **Verify** again: a point that cites no valid note, or contains a number not present in the
   notes it cites, is **dropped**. Evidence quotes are attached by code from the cited notes.

Each summary records how much was thrown away (`provenance.notes_dropped`, `items_dropped`),
so the amount filtered out is visible per summary. On HDFC Bank's call, 6 of 41 extracted
notes failed grounding and were dropped.

**LLM client (`summarize/llm/`):**
- The model chain (`gemini-3.6-flash`, then `gemini-3-flash-preview`, then `gemini-3.5-flash-lite`) is
  configurable. **Each model is tried on every key before the next model**, starting from a
  rotating key so parallel calls spread across all keys.
- A circuit breaker skips what can't answer, using a different scope for each failure:
  - per-minute quota: that key, for a minute;
  - daily quota: that key, until midnight Pacific (when Gemini resets it);
  - repeated 503s/stalls: that model on every key (it's Google's capacity, not our key; on
    26 Nov `3.6-flash` held requests ~175 s and then returned 503 all day);
  - 404: the model for hours;
  - bad key: that key for every model.
- If everything is skipped, the call waits for the earliest target to reopen instead of
  failing, then gives up and lets the job queue retry later.
- The SDK's own retries are off, and every attempt has its own timeout.
- Responses are validated against Pydantic schemas (JSON-schema constrained output). Invalid
  JSON counts as a model failure.
- Map outputs are cached on disk by a hash of the full request (prompt, speakers, schema), so a retried job doesn't pay
  twice.
- Prompts are versioned (`map-v2`, `reduce-v2`), and the versions are recorded in every summary.
- Extraction runs with low thinking (about 10x faster on Flash). The reduce step uses medium
  thinking with a 32k output budget, since thinking tokens count against it.

### 4. Real-time & serving

- **One process, one command.** `concall serve` runs FastAPI and starts the watcher loops and
  N workers as asyncio tasks.
- **Durable job queue in the database**, with two job kinds: `process_filing`, then `summarize_call`.
  - Jobs are claimed atomically (compare-and-set), so two workers never take the same one.
  - A running job sends a heartbeat. Only the worker that still holds the claim can mark it
    done or failed, so a stalled worker can't overwrite a newer result.
  - Matching a transcript to a call happens under a per-company lock, re-checking the file
    hash, call date and quarter inside the same transaction.
  - When every LLM key is out of daily quota, the job waits until the reset instead of burning
    its retries.
  - Retryable failures back off at 30 s, 2 m, 8 m and so on, up to 2 h. After 5 attempts the job is
    parked as dead and the call is marked `failed` with the error.
  - Jobs interrupted by a restart are re-queued.
  - Every step is idempotent, so re-running a job is safe.
- **Event store and WebSocket.** Each event is written in the same transaction as the state
  change it reports, and fanned out to subscribers after the commit, so a stored change never
  lacks its event. A slow subscriber is dropped instead of growing memory; it can reconnect with
  `?since=`.
- **UI:** one static page with no build step. Companies with status; the summary with a
  `[quote]` toggle beside every point showing the verbatim evidence, speaker and page; key
  numbers table, tone, Q&A, risks; Markdown / JSON tabs; a live feed. It updates itself from
  the WebSocket.
- **Production habits:**
  - typed settings from env (`.env.example`);
  - JSON logs with a correlation id per request/job (`x-request-id` echoed), rotated daily;
  - error hierarchy mapped to one error envelope;
  - Alembic migrations, run on start;
  - UTC-normalised timestamps (SQLite has no timezone type);
  - SQLite in WAL mode (the database URL is configurable; another database needs its async driver);
  - `docker compose up` runs it from the official uv image, with no custom image to build;
  - ruff, mypy `--strict`, and 154 tests (no network; the LLM is a scripted fake that still
    exercises the real grounding).

---

## Output schema (and what changed from the brief)

Field names follow the example in the brief, with these changes:

```jsonc
{
  "company": "HDFC Bank Limited", "nse_symbol": "HDFCBANK", "scrip_code": "500180",
  "isin": "INE040A01018", "sector": "Banking", "quarter": "Q2 FY27", "call_date": "2026-10-17",
  "source": "NSE", "source_url": "https://nsearchives.nseindia.in/corporate/...pdf",
  "sources": [{"exchange": "NSE", "url": "…", "filed_at": "…", "reference": "…"},
              {"exchange": "BSE", "url": "…", "filed_at": "…", "reference": "…"}],
  "tldr": [{"text": "…", "evidence": [{"quote": "…", "speaker": "Sashidhar Jagdishan", "role": "management", "page": 3}]}],
  "management_commentary": [{"text": "…", "evidence": […]}],
  "guidance": [{"text": "…", "evidence": […]}],
  "segment_performance": [{"segment": "Retail", "notes": "…", "evidence": […]}],
  "key_metrics": [{"metric": "Gross NPA", "value": "1.11%", "period": "Q2 FY27", "context": "…", "evidence": […]}],
  "notable_qa": [{"question": "…", "answer": "…", "asked_by": "Piran Engineer", "firm": "CITIC Securities",
                  "answered_by": ["Srinivasan Vaidyanathan"], "evidence": [/* question quote, answer quote */]}],
  "risks": [{"text": "…", "evidence": […]}],
  "tone": {"score": 1, "label": "confident", "rationale": "…", "evidence": […]},
  "transcript": {"pages": 17, "words": 8973, "sha256": "…", "ocr_pages": [], "warnings": []},
  "provenance": {"schema_version": "1.0", "prompt_versions": {"map": "map-v2", "reduce": "reduce-v2"},
                 "models_used": ["…"], "llm_calls": 4, "chunks": 3, "notes_extracted": 41,
                 "notes_grounded": 35, "notes_dropped": 6, "items_dropped": 0, "…": "…"}
}
```

- **Every item is `{text, evidence[]}` instead of a bare string.** A reader (or a downstream
  model) can check any claim against the exact words, speaker and page.
- **`key_metrics` gains `period`.** "18.8%" means nothing without "YoY, Q2 FY27".
- **`notable_qa` gains `firm` and `answered_by`.** The analyst's firm is useful context.
- **`tone`** (-2 to +2 with a cited rationale) covers the sentiment bonus.
- **`sources[]` instead of one `source`.** The same call is filed on both exchanges.
  `source`/`source_url` are kept for compatibility (the first filing).
- **`transcript` and `provenance`** record which file, which models, which prompt versions,
  and how much verification dropped. Without these you can't compare runs or debug a bad
  summary.

The Markdown is rendered from the JSON (never generated separately), with footnoted verbatim
quotes.

## Sample outputs

`samples/<SYMBOL>/` has `transcript.txt` (the cleaned text the summary was built from),
`summary.json` and `summary.md` for every processed call. The original PDFs are linked in each
summary's `sources`. Results of the Q2 FY27 run (27 Nov 2026):

| Company | Call | Transcript | Grounded notes (dropped) | Key metrics / Q&A | Tone | Notes |
|---|---|---|---|---|---|---|
| HDFC Bank | 17 Oct | 17 pp | 41 (5) | 7 / 6 | +1 | |
| ICICI Bank | 17 Oct | 42 pp | 35 (0) | 8 / 6 | +1 | PDF bundles the media call; earnings call kept |
| Infosys | 23 Oct | 48 pp | 47 (9) | 8 / 5 | +1 | filed under "Updates", not the concall category |
| TCS | 8 Oct | 29 pp | 51 (3) | 10 / 6 | +1 | |
| Mahindra & Mahindra | 5 Nov | 18 pp | 47 (7) | 6 / 6 | +2 | in-person analyst meet, no moderator |
| Bajaj Auto | 27 Oct | 22 pp | 37 (11) | 6 / 5 | +1 | |
| Sun Pharma | 30 Oct | 19 pp | 38 (9) | 6 / 6 | +1 | |
| Dr. Reddy's | 23 Oct | 19 pp | 46 (7) | 6 / 6 | +1 | exchange PDF was a cover letter; transcript fetched from the linked company PDF |
| Maruti Suzuki | 27 Oct | — | — | — | — | `link_only`: the filing only links to an investor web page |

Each run took 1–3 minutes per call on the free tier. `gemini-3.6-flash` was overloaded that
day, so most summaries came from the next model in the chain (`provenance.models_used`).

## Limitations / known issues

- **Polling, not push.** Neither exchange offers a push feed, so detection latency is about
  one RSS poll (up to 60 s) on NSE and up to 5 min on BSE.
- **BSE archives attachments.** After a few weeks a file moves from `AttachLive/` to
  `AttachHis/` while the announcement keeps the old link; the downloader tries the archive on a
  404.
- **BSE depends on TLS impersonation.** If BSE changes its bot rules, the BSE source degrades
  (health shows it, and it backs off) while NSE keeps the pipeline working. BSE XBRL isn't
  parsed (NSE's is).
- **Speaker parsing is heuristic.** At in-person analyst meets (M&M) analysts are often
  introduced by first name only, without a firm. A speaker who is never introduced and has a
  one-word label can stay inside the previous turn, and a quote that spans that boundary can be
  attributed to the wrong person.
- **Number check is lexical.** It catches invented or altered figures, but not a correct
  number attached to the wrong metric within the same sentence. Unit conversions are
  deliberately rejected (conservative).
- **"Link only" stays link only.** When a filing only points to a company web page (Maruti
  this quarter), we don't crawl company websites.
- **Free-tier LLM capacity is the bottleneck.** A 40-page transcript is about 5 LLM calls.
  With the preferred model overloaded, the chain falls back, which costs latency, and the model
  used is recorded per summary.
- **Single instance.** The job queue is safe for several workers in one process, and a lock
  file keeps a second process off the same data directory. Several processes would need Postgres (`SELECT … FOR UPDATE SKIP LOCKED`) and Redis/LISTEN-NOTIFY
  for the event fan-out. Both sit behind small interfaces (`JobQueue`, `EventBus`).
- **Event ordering assumes SQLite's serialised writes.** Live delivery skips ids it has
  already sent. On Postgres, ids are assigned at insert, not commit, so two concurrent
  publishes could commit out of order. A move to Postgres should deliver by commit order
  (LISTEN/NOTIFY) or tolerate gaps.
- OCR is wired but untested on a real scanned filing: none of the sampled companies filed one.

## What I'd do with more time

- **An evaluation set**: 20 transcripts with hand-checked key metrics and guidance, scoring
  recall (did we get the NIM?) and precision per prompt version. Right now faithfulness is
  enforced but recall is only spot-checked.
- An **LLM-as-judge pass** on the final summary (a different model family) for subtler errors
  the lexical checks can't see, such as a right number attached to the wrong metric.
- **Cross-quarter memory**: compare this quarter's guidance with what management said last
  quarter ("said 15% loan growth, delivered 12%"). That is the most valuable signal for an
  analyst.
- Watch the whole market instead of 9 companies (the RSS path already sees everything; the
  limit is LLM budget), with priority by market cap.
- Postgres + a separate worker deployment, metrics (Prometheus: detection latency,
  filing-to-summary latency, drop rates), and alerting on feed health.
- Audio-only calls: transcribe the recording (with speaker diarisation) when the written
  transcript is late.

## Layout

```
src/concall/
  core/        config (env), logging (JSON + correlation id), errors, polite HTTP client
  domain/      stage contracts (Announcement, Transcript, Turn), Indian fiscal periods
  ingest/      NSE RSS + API, BSE API, classifier, company registry, downloader
  extract/     PDF to clean turns (cleaner, speakers, metadata, OCR), XBRL parser
  summarize/   chunker, prompts (versioned), map/ground/reduce/verify, Markdown renderer,
               llm/ (provider, client with key rotation + fallback, circuit breaker, mock)
  pipeline/    service (orchestration), durable job queue, event bus, watcher, worker, runtime
  api/         FastAPI app, routers (calls, live/WebSocket), static UI
  db/          SQLAlchemy models, session, migrations runner
migrations/    Alembic
tests/         154 tests: classifier, sources, HTTP retry/pacing, extraction, grounding,
               LLM fallback, end-to-end pipeline + API + WebSocket
```
