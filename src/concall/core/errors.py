"""Error hierarchy.

`AppError` subclasses carry an HTTP status and a stable machine code, so the API can turn any
of them into the same error envelope. Pipeline errors say whether a retry can help.
"""

from __future__ import annotations

from typing import Any, Literal

ErrorCode = Literal[
    "VALIDATION_ERROR",
    "NOT_FOUND",
    "CONFLICT",
    "UPSTREAM_ERROR",
    "SERVICE_UNAVAILABLE",
    "INTERNAL",
]


class AppError(Exception):
    status_code: int = 500
    code: ErrorCode = "INTERNAL"

    def __init__(self, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class BadRequestError(AppError):
    status_code = 400
    code = "VALIDATION_ERROR"


class NotFoundError(AppError):
    status_code = 404
    code = "NOT_FOUND"


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"


class UpstreamError(AppError):
    """A dependency (exchange, LLM provider) failed after retries."""

    status_code = 502
    code = "UPSTREAM_ERROR"

    def __init__(
        self,
        service: str,
        message: str,
        *,
        retryable: bool = True,
        retry_after: float | None = None,
        details: Any = None,
    ):
        super().__init__(f"{service}: {message}", details=details)
        self.service = service
        self.retryable = retryable
        # Set when the dependency said when it'll be back (e.g. a daily quota reset): the job
        # waits that long and the attempt doesn't count, since nothing was actually tried.
        self.retry_after = retry_after


class PipelineError(Exception):
    """A stage could not finish for this item. `retryable=False` parks the job for good."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable
