"""Database tables.

companies   tracked companies (seeded from companies.yaml)
documents   every file downloaded, keyed by URL, with its sha256 (download cache + dedup)
filings     every concall-related disclosure seen on an exchange (one row per exchange item)
calls       one earnings call; NSE and BSE filings of the same call point at the same row
jobs        durable work queue, so a restart resumes where it stopped
events      append-only log of what happened; the WebSocket replays it to late subscribers
source_state health of each feed (last success, consecutive failures, conditional-GET tags)
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from concall.domain.models import CallStatus, Exchange, FilingKind


class UtcDateTime(TypeDecorator[datetime]):
    """Stores datetimes as UTC and always returns them timezone-aware.

    SQLite has no timezone type: without this, an IST filing time and a UTC job time would be
    stored as bare wall-clock strings and compared wrongly.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given to a UTC column")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSON, list[Any]: JSON}


def _enum(cls: type) -> Enum:
    # Store the values ("transcript"), not the member names, and skip native DB enums so
    # adding a member never needs an ALTER TYPE.
    return Enum(cls, native_enum=False, length=32, values_callable=lambda e: [m.value for m in e])


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), server_default=func.now(), onupdate=func.now()
    )


class Company(TimestampMixin, Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    nse_symbol: Mapped[str] = mapped_column(String(32), unique=True)
    bse_code: Mapped[str | None] = mapped_column(String(16), unique=True)
    isin: Mapped[str | None] = mapped_column(String(16))
    sector: Mapped[str | None] = mapped_column(String(64))
    aliases: Mapped[list[Any]] = mapped_column(default=list)

    calls: Mapped[list[Call]] = relationship(back_populates="company")


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(1024), unique=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    path: Mapped[str] = mapped_column(String(512))
    size: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(128))
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime(), server_default=func.now())


class Filing(TimestampMixin, Base):
    __tablename__ = "filings"
    __table_args__ = (UniqueConstraint("exchange", "exchange_ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    exchange: Mapped[Exchange] = mapped_column(_enum(Exchange))
    exchange_ref: Mapped[str] = mapped_column(String(256))
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    kind: Mapped[FilingKind] = mapped_column(_enum(FilingKind))
    headline: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(256))
    filed_at: Mapped[datetime] = mapped_column(UtcDateTime(), index=True)
    attachment_url: Mapped[str | None] = mapped_column(String(1024))
    xbrl_url: Mapped[str | None] = mapped_column(String(1024))
    transcript_link: Mapped[str | None] = mapped_column(String(1024))
    call_date: Mapped[date | None] = mapped_column(Date)
    # What processing concluded: pending -> linked | duplicate | not_transcript | failed
    outcome: Mapped[str] = mapped_column(String(32), default="pending")
    call_id: Mapped[int | None] = mapped_column(ForeignKey("calls.id"), index=True)
    raw: Mapped[dict[str, Any]] = mapped_column(default=dict)

    company: Mapped[Company] = relationship()
    call: Mapped[Call | None] = relationship(back_populates="filings")


class Call(TimestampMixin, Base):
    __tablename__ = "calls"
    __table_args__ = (Index("ix_calls_company_date", "company_id", "call_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    status: Mapped[CallStatus] = mapped_column(_enum(CallStatus), index=True)
    quarter: Mapped[str | None] = mapped_column(String(16))
    call_date: Mapped[date | None] = mapped_column(Date)
    # The transcript we summarised: which file, and where it came from.
    transcript_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    transcript_url: Mapped[str | None] = mapped_column(String(1024))
    link_only_url: Mapped[str | None] = mapped_column(String(1024))
    page_count: Mapped[int | None] = mapped_column(Integer)
    word_count: Mapped[int | None] = mapped_column(Integer)
    ocr_pages: Mapped[list[Any]] = mapped_column(default=list)
    transcript_text: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    summary_md: Mapped[str | None] = mapped_column(Text)
    tone_score: Mapped[float | None] = mapped_column()
    error: Mapped[str | None] = mapped_column(Text)
    summarized_at: Mapped[datetime | None] = mapped_column(UtcDateTime())

    company: Mapped[Company] = relationship(back_populates="calls")
    filings: Mapped[list[Filing]] = relationship(back_populates="call")


class Job(TimestampMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_ready", "status", "run_after"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    ref_id: Mapped[int] = mapped_column(Integer)
    # One live job per (kind, ref): enqueueing the same work twice is a no-op.
    dedupe_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|done|dead
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_after: Mapped[datetime] = mapped_column(UtcDateTime(), server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    last_error: Mapped[str | None] = mapped_column(Text)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    call_id: Mapped[int | None] = mapped_column(Integer, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), server_default=func.now())


class SourceState(Base):
    __tablename__ = "source_state"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)  # "nse_rss", "bse:500180"
    last_success_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    last_attempt_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    last_error: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    etag: Mapped[str | None] = mapped_column(String(256))
    last_modified: Mapped[str | None] = mapped_column(String(64))
