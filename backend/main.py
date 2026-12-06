"""
Daisy Risk Engine - FastAPI Backend

Financial risk analytics engine with portfolio management,
risk calculations, and real-time data processing.
"""

from fastapi import FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime
from decimal import Decimal
import asyncio
import math
import time
import numpy as np
import orjson
import pandas as pd
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import Receive, Scope, Send
from typing import Callable, Any

from app.config import settings
from app.core.observability import ObservabilityMiddleware, metrics_registry
from app.db.database import init_db, close_db_connections
from app.db.migrations import run_startup_migrations
from app.api import portfolio, data, analytics, websocket, equity_research, ai_context, ledger, mutual_funds, derivatives, macro, filings_alerts, health_brief, decision_engine
from app.services.lake_scheduler import lake_scheduler
from app.services.sqlite_backup_service import backup_scheduler
from app.utils.logger import setup_logger


# Setup logging
logger = setup_logger(__name__)


class _HealthExemptHTTPSRedirectMiddleware(HTTPSRedirectMiddleware):
    """Keep internal container health probes on the loopback HTTP listener.

    Production currently terminates no TLS inside Uvicorn; redirecting the
    health endpoint would make the Docker/Compose probe follow an unusable
    HTTPS URL.  Public application routes still receive the production
    redirect posture.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in {"/health", "/api/v1/health"}:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf/-Inf) with None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(v) for v in value]
    return value


_ORJSON_OPTIONS = orjson.OPT_SERIALIZE_NUMPY | orjson.OPT_NON_STR_KEYS


def _orjson_default(obj: Any) -> Any:
    """Fallback serializer for types not natively handled by orjson."""
    if isinstance(obj, Decimal):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, (datetime, date)):
        if pd.isna(obj):
            return None
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, np.generic):
        val = obj.item()
        if isinstance(val, float) and not math.isfinite(val):
            return None
        return val
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


class FinEngineORJSONResponse(JSONResponse):
    """RFC 8259 compliant orjson Response with NumPy/Decimal/date/Pydantic support."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return orjson.dumps(
            content,
            default=_orjson_default,
            option=_ORJSON_OPTIONS,
        )


# Backward-compatible alias preserved for existing tests and exception handlers.
SafeJSONResponse = FinEngineORJSONResponse


def _configure_pandas_acceleration() -> None:
    """Keep Bottleneck disabled so pandas.std() matches NumPy two-pass IEEE-754 round-off."""
    pd.set_option("compute.use_bottleneck", False)


_configure_pandas_acceleration()


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses"""

    async def dispatch(self, request: Request, call_next: Callable) -> Any:
        start_time = time.perf_counter()

        response = await call_next(request)

        # Add security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        if settings.environment == "production" or request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        # Add custom headers
        response.headers["X-API-Version"] = "v1"
        response.headers["X-Response-Time"] = f"{time.perf_counter() - start_time:.3f}s"

        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    logger.info("Starting Daisy Risk Engine Backend")
    _configure_pandas_acceleration()

    # Initialize database
    await init_db()
    migration_summary = await asyncio.to_thread(run_startup_migrations)
    if migration_summary.get("applied"):
        logger.info("Applied SQLite migrations: %s", migration_summary["applied"])
    logger.info("Database initialized")

    try:
        await lake_scheduler.start()
        await backup_scheduler.start()
        yield
    finally:
        # Cleanup on shutdown — isolate each teardown step and always dispose DB connections
        logger.info("Shutting down Daisy Risk Engine Backend")
        ws_shutdown_error: Exception | None = None
        try:
            try:
                await backup_scheduler.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to stop backup_scheduler cleanly: %s", exc)
            try:
                await lake_scheduler.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to stop lake_scheduler cleanly: %s", exc)
            try:
                task = websocket.update_task
                if task and not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                bs_task = websocket.broker_stream_task
                if bs_task and not bs_task.done():
                    bs_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await bs_task
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to stop websocket tasks cleanly: %s", exc)
                ws_shutdown_error = exc
        finally:
            await close_db_connections()
        if ws_shutdown_error is not None:
            raise ws_shutdown_error


# Create FastAPI application
app = FastAPI(
    title="Daisy Risk Engine API",
    description="Financial risk analytics engine for portfolio management",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    default_response_class=FinEngineORJSONResponse,
    lifespan=lifespan,
)

# Middleware stack (Starlette executes in LIFO order: last added = outermost):
# Request flow:
#   [prod: _HealthExemptHTTPSRedirect -> TrustedHost] -> SecurityHeaders -> CORS -> GZip -> App
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(ObservabilityMiddleware)

if settings.environment == "production":
    # Hosts come from Settings (env ALLOWED_HOSTS), the same source as the CORS
    # origins above.
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.allowed_hosts,
    )
    app.add_middleware(_HealthExemptHTTPSRedirectMiddleware)

# Validation exception handler (prevents NaN/Inf in request bodies from turning 422 into 500)
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Return RFC 8259 compliant 422 response even when invalid inputs contain NaN/Inf."""
    return SafeJSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_sanitize_json_value(exc.errors()))},
    )


# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler. Must return a Response (never a plain dict),
    otherwise Starlette raises a secondary failure while handling the error."""
    method = getattr(request, "method", "UNKNOWN")
    url = getattr(request, "url", None)
    path = getattr(url, "path", "UNKNOWN") if url is not None else "UNKNOWN"
    logger.error(
        "Unhandled application error (%s) on %s %s",
        type(exc).__name__,
        method,
        path,
    )
    return SafeJSONResponse(
        status_code=500,
        content={
            "error": "Internal server error",
            "message": "An unexpected error occurred",
            "status_code": 500,
        },
    )

# Include routers
app.include_router(
    ledger.router,
    prefix="/api/v1/portfolio",
    tags=["Portfolio Ledger"],
)

app.include_router(
    health_brief.router,
    prefix="/api/v1/portfolio",
    tags=["Portfolio Health Brief"],
)

app.include_router(
    decision_engine.router,
    prefix="/api/v1/decisions",
    tags=["Portfolio Decision & Action Center"],
)

app.include_router(
    mutual_funds.router,
    prefix="/api/v1/mutual-funds",
    tags=["Mutual Funds"],
)

app.include_router(
    derivatives.router,
    prefix="/api/v1/derivatives",
    tags=["Derivatives & F&O"],
)

app.include_router(
    macro.router,
    prefix="/api/v1/macro",
    tags=["Macro & FX"],
)

app.include_router(
    portfolio.router,
    prefix="/api/v1/portfolio",
    tags=["portfolio"]
)

app.include_router(
    data.router,
    prefix="/api/v1/data",
    tags=["data"]
)

app.include_router(
    analytics.router,
    prefix="/api/v1/analytics",
    tags=["analytics"]
)

app.include_router(
    websocket.router,
    prefix="/api/v1/ws",
    tags=["websocket"]
)

app.include_router(
    equity_research.router,
    prefix="/api/v1",
    tags=["equity_research"]
)

app.include_router(
    ai_context.router,
    prefix="/api/v1/ai",
    tags=["ai_context"]
)

app.include_router(
    filings_alerts.router,
    prefix="/api/v1",
    tags=["Filings, Alerts & Lake"],
)

# Health check endpoint
@app.get("/health")
@app.get("/api/v1/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "service": "Daisy Risk Engine",
        "version": "0.1.0",
        "environment": settings.environment
    }

@app.get("/api/v1/system/metrics")
async def get_system_metrics(
    format: str | None = Query(
        default=None,
        description="Output format: default JSON or 'prometheus' for Prometheus text exposition.",
    ),
):
    """Return in-process HTTP, Rust/Python kernel, and cache telemetry."""
    if format and format.strip().lower() == "prometheus":
        return PlainTextResponse(
            content=metrics_registry.to_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )
    return metrics_registry.snapshot()


@app.get("/v1/models")
async def list_models():
    """Expose an honest OpenAI-compatible discovery response.

    FinEngine currently provides analytics and LLM-ready prompt/dossier APIs;
    it does not host an LLM or proxy chat completions.  Returning an empty
    standards-shaped list prevents generic clients from treating a missing
    route as a server error without inventing model IDs.
    """
    return {"object": "list", "data": []}


# Root endpoint
@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": "Daisy Risk Engine API",
        "docs": "/docs",
        "health": "/health"
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        log_level="info"
    )
