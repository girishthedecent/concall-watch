"""Structured logging with a per-request / per-job correlation id.

`log.info("Filing detected", extra={"symbol": "TCS"})` -> one JSON line (or a readable line in
dev) that also carries the correlation id of whatever request or job is running.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

correlation_id: ContextVar[str] = ContextVar("correlation_id", default="-")

# Attributes every LogRecord has; anything else came from `extra=` and is logged as a field.
_STANDARD = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:12]


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in record.__dict__.items() if k not in _STANDARD}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "cid": correlation_id.get(),
            **_fields(record),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        extras = " ".join(f"{k}={v}" for k, v in _fields(record).items())
        cid = correlation_id.get()
        line = f"{ts} {record.levelname:<7} [{cid}] {record.name}: {record.getMessage()}"
        if extras:
            line += f"  {extras}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def setup_logging(level: str = "INFO", as_json: bool = False, logs_dir: Path | None = None) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level.upper())

    console = logging.StreamHandler()
    console.setFormatter(JsonFormatter() if as_json else ConsoleFormatter())
    root.addHandler(console)

    if logs_dir is not None:
        # Always JSON on disk, rotated daily, two weeks kept.
        file_handler = logging.handlers.TimedRotatingFileHandler(
            logs_dir / "concall.log", when="midnight", backupCount=14, encoding="utf-8"
        )
        file_handler.setFormatter(JsonFormatter())
        root.addHandler(file_handler)

    # Third-party loggers are chatty at INFO.
    for noisy in (
        "httpx",
        "httpx2",
        "httpcore",
        "google_genai",
        "aiosqlite",
        "sqlalchemy.engine",
        "alembic",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
