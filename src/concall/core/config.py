"""Runtime settings, read once from the environment (and `.env`).

API keys come only from the environment, never from code or config files.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CommaList = Annotated[list[str], NoDecode]


def _split(value: object) -> object:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: Literal["dev", "prod", "test"] = "dev"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    log_json: bool = False

    data_dir: Path = Path("data")
    database_url: str = ""  # empty -> sqlite file inside data_dir
    companies_file: Path = Path("companies.yaml")

    # Sources
    nse_enabled: bool = True
    bse_enabled: bool = True
    nse_rss_url: str = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
    # NSE moved its API from nseindia.com to nseindia.in (the .com host now 301s there).
    nse_api_base: str = "https://www.nseindia.in/api"
    bse_api_base: str = "https://api.bseindia.com/BseIndiaAPI/api"
    bse_attachment_base: str = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"

    # How often each feed is polled. The RSS is one cheap request for the whole market, so it
    # runs often; the per-company APIs reconcile anything the RSS window missed.
    rss_poll_seconds: int = 60
    nse_api_poll_seconds: int = 600
    bse_poll_seconds: int = 300
    # How far back the per-company polls look (transcripts trail the call by up to ~5 days).
    lookback_days: int = 10
    # Minimum gap between two requests to the same host. Be polite: the exchanges throttle.
    min_request_interval_seconds: float = 2.5
    http_timeout_seconds: float = 30.0
    http_max_retries: int = 3
    max_pdf_bytes: int = 40 * 1024 * 1024
    user_agent: str = "Mozilla/5.0 (compatible; concall-pipeline/0.1)"

    # Workers
    worker_concurrency: int = 2
    job_max_attempts: int = 5
    job_stale_after_seconds: int = 900

    # LLM
    gemini_api_keys: Annotated[list[SecretStr], NoDecode] = Field(default_factory=list)
    # Tried in order; each model is tried on every key before the next model.
    llm_models: CommaList = Field(
        default_factory=lambda: [
            "gemini-3.6-flash",
            "gemini-3-flash-preview",
            "gemini-3.5-flash-lite",
        ]
    )
    llm_concurrency: int = 4
    llm_timeout_seconds: float = 150.0
    llm_max_retries: int = 4  # rounds over all modelsxkeys
    # A key that hits a per-minute quota is skipped this long; an overloaded model (503) too.
    llm_quota_cooloff_seconds: int = 65
    llm_overload_cooloff_seconds: int = 120
    llm_mock: bool = False  # scripted responses for tests / offline demos

    # Summarization
    chunk_target_tokens: int = 6000
    chunk_max_tokens: int = 9000
    grounding_min_score: float = 88.0  # rapidfuzz partial_ratio, 0-100

    @field_validator("gemini_api_keys", "llm_models", mode="before")
    @classmethod
    def _comma_separated(cls, value: object) -> object:
        return _split(value)

    @property
    def db_url(self) -> str:
        return (
            self.database_url or f"sqlite+aiosqlite:///{(self.data_dir / 'concall.db').resolve()}"
        )

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.files_dir, self.logs_dir):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
