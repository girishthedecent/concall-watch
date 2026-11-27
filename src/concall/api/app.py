"""FastAPI application: REST + WebSocket + the static UI, with the pipeline running alongside."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from concall.api.routers import calls, live
from concall.api.schemas import ErrorBody
from concall.core.config import Settings, get_settings
from concall.core.errors import AppError
from concall.core.logging import correlation_id, new_correlation_id
from concall.pipeline.runtime import Runtime

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


def _error(status: int, message: str, code: str, details: object = None) -> JSONResponse:
    body = ErrorBody(
        message=message, code=code, correlation_id=correlation_id.get(), details=details
    )
    return JSONResponse(body.model_dump(), status_code=status)


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    run_pipeline: bool = True,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        rt = runtime or Runtime(settings)
        await rt.prepare()
        if run_pipeline:
            rt.start()
        app.state.runtime = rt
        try:
            yield
        finally:
            await rt.stop()

    app = FastAPI(
        title="Concall pipeline",
        version="0.1.0",
        description="NSE/BSE concall transcripts to grounded summaries, live over WebSocket.",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def correlate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        cid = request.headers.get("x-request-id", "")[:64] or new_correlation_id()
        token = correlation_id.set(cid)
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            # Handled here rather than by an exception handler, while the correlation id is
            # still set, so the log line and the 500 body both carry it.
            log.exception("Unhandled error")
            response = _error(500, "Internal error", "INTERNAL")
        finally:
            correlation_id.reset(token)
        response.headers["x-request-id"] = cid
        if request.url.path.startswith("/api/"):
            log.info(
                "Request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "ms": round((time.monotonic() - started) * 1000),
                    "cid": cid,
                },
            )
        return response

    @app.exception_handler(AppError)
    async def app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error(exc.status_code, exc.message, exc.code, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(422, "Invalid request", "VALIDATION_ERROR", exc.errors())

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("Unhandled error")
        return _error(500, "Internal error", "INTERNAL")

    app.include_router(live.router)
    app.include_router(calls.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app
