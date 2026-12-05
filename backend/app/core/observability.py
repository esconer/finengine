"""Lightweight, thread-safe observability middleware, structured JSON request
logging, and in-process telemetry registry for local-first FinEngine.

Exposes per-route request/error/latency (p50/p95) telemetry, Rust vs. Python
kernel dispatch counts, and TTL cache hit/miss counters in both JSON and
Prometheus text exposition formats.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Deque, Dict
import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.utils.logger import setup_logger

logger = setup_logger("app.observability")

_DEFAULT_RING_SIZE = 512


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile on a non-empty pre-sorted list."""
    if not sorted_values:
        return 0.0
    n = len(sorted_values)
    if n == 1:
        return round(sorted_values[0], 3)
    pos = (pct / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(sorted_values[lo], 3)
    weight = pos - lo
    val = sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight
    return round(val, 3)


def _prom_escape(value: str) -> str:
    """Escape label values per Prometheus text exposition format."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class MetricsRegistry:
    """Thread-safe in-process telemetry registry."""

    def __init__(self, *, max_latency_samples: int = _DEFAULT_RING_SIZE) -> None:
        self._lock = threading.RLock()
        self._max_samples = max(16, int(max_latency_samples))
        self._started_at = time.monotonic()
        self._routes: Dict[str, Dict[str, Any]] = {}
        self._kernels: Dict[str, Dict[str, int]] = {}
        self._caches: Dict[str, Dict[str, int]] = {}

    def reset(self) -> None:
        """Clear all recorded metrics (intended for unit tests)."""
        with self._lock:
            self._started_at = time.monotonic()
            self._routes.clear()
            self._kernels.clear()
            self._caches.clear()

    def record_request(self, route: str, status_code: int, duration_ms: float) -> None:
        """Record an HTTP request observation for a normalized route key."""
        dur = float(duration_ms) if math.isfinite(duration_ms) and duration_ms >= 0.0 else 0.0
        with self._lock:
            entry = self._routes.get(route)
            if entry is None:
                entry = {
                    "count": 0,
                    "errors": 0,
                    "client_errors": 0,
                    "latencies_ms": deque(maxlen=self._max_samples),
                }
                self._routes[route] = entry
            entry["count"] += 1
            if status_code >= 500:
                entry["errors"] += 1
            elif status_code >= 400:
                entry["client_errors"] += 1
            entry["latencies_ms"].append(dur)

    def record_kernel_call(self, kernel: str, engine: str) -> None:
        """Record a numeric kernel execution (`engine` in {'rust', 'python'})."""
        eng = "rust" if str(engine).lower() == "rust" else "python"
        with self._lock:
            bucket = self._kernels.get(kernel)
            if bucket is None:
                bucket = {"rust": 0, "python": 0}
                self._kernels[kernel] = bucket
            bucket[eng] += 1

    def record_cache_event(self, cache: str, hit: bool) -> None:
        """Record a TTL cache hit or miss."""
        with self._lock:
            bucket = self._caches.get(cache)
            if bucket is None:
                bucket = {"hits": 0, "misses": 0}
                self._caches[cache] = bucket
            if hit:
                bucket["hits"] += 1
            else:
                bucket["misses"] += 1

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable telemetry snapshot."""
        with self._lock:
            uptime = round(max(0.0, time.monotonic() - self._started_at), 3)
            routes_out: Dict[str, Dict[str, Any]] = {}
            total_requests = 0
            total_errors = 0
            for route, entry in sorted(self._routes.items()):
                samples: Deque[float] = entry["latencies_ms"]
                ordered = sorted(samples)
                count = int(entry["count"])
                errors = int(entry["errors"])
                client_errors = int(entry["client_errors"])
                total_requests += count
                total_errors += errors
                routes_out[route] = {
                    "count": count,
                    "errors": errors,
                    "client_errors": client_errors,
                    "p50_ms": _percentile(ordered, 50.0),
                    "p95_ms": _percentile(ordered, 95.0),
                }

            kernels_out: Dict[str, Dict[str, int]] = {}
            rust_total = 0
            python_total = 0
            for kernel, counts in sorted(self._kernels.items()):
                r_cnt = int(counts["rust"])
                p_cnt = int(counts["python"])
                rust_total += r_cnt
                python_total += p_cnt
                kernels_out[kernel] = {
                    "rust": r_cnt,
                    "python": p_cnt,
                    "total": r_cnt + p_cnt,
                }

            caches_out: Dict[str, Dict[str, Any]] = {}
            for cache, counts in sorted(self._caches.items()):
                hits = int(counts["hits"])
                misses = int(counts["misses"])
                total = hits + misses
                caches_out[cache] = {
                    "hits": hits,
                    "misses": misses,
                    "hit_rate": round(hits / total, 4) if total > 0 else None,
                }

        return {
            "uptime_seconds": uptime,
            "requests_total": total_requests,
            "errors_total": total_errors,
            "routes": routes_out,
            "kernels": kernels_out,
            "kernel_totals": {"rust": rust_total, "python": python_total},
            "caches": caches_out,
        }

    def to_prometheus(self) -> str:
        """Render current telemetry in Prometheus text exposition format (0.0.4)."""
        snap = self.snapshot()
        lines: list[str] = [
            "# HELP finengine_uptime_seconds Process uptime in seconds.",
            "# TYPE finengine_uptime_seconds gauge",
            f"finengine_uptime_seconds {snap['uptime_seconds']}",
            "# HELP finengine_http_requests_total Total HTTP requests per route.",
            "# TYPE finengine_http_requests_total counter",
        ]
        for route, stats in snap["routes"].items():
            esc = _prom_escape(route)
            lines.append(f'finengine_http_requests_total{{route="{esc}"}} {stats["count"]}')

        lines.extend(
            [
                "# HELP finengine_http_errors_total Total HTTP 5xx errors per route.",
                "# TYPE finengine_http_errors_total counter",
            ]
        )
        for route, stats in snap["routes"].items():
            esc = _prom_escape(route)
            lines.append(f'finengine_http_errors_total{{route="{esc}"}} {stats["errors"]}')

        lines.extend(
            [
                "# HELP finengine_http_request_duration_ms HTTP request latency percentiles in ms.",
                "# TYPE finengine_http_request_duration_ms gauge",
            ]
        )
        for route, stats in snap["routes"].items():
            esc = _prom_escape(route)
            lines.append(
                f'finengine_http_request_duration_ms{{route="{esc}",quantile="0.5"}} {stats["p50_ms"]}'
            )
            lines.append(
                f'finengine_http_request_duration_ms{{route="{esc}",quantile="0.95"}} {stats["p95_ms"]}'
            )

        lines.extend(
            [
                "# HELP finengine_kernel_calls_total Numeric kernel calls by kernel and engine.",
                "# TYPE finengine_kernel_calls_total counter",
            ]
        )
        for kernel, counts in snap["kernels"].items():
            esc = _prom_escape(kernel)
            lines.append(
                f'finengine_kernel_calls_total{{kernel="{esc}",engine="rust"}} {counts["rust"]}'
            )
            lines.append(
                f'finengine_kernel_calls_total{{kernel="{esc}",engine="python"}} {counts["python"]}'
            )

        lines.extend(
            [
                "# HELP finengine_cache_events_total Cache hit/miss events by cache name.",
                "# TYPE finengine_cache_events_total counter",
            ]
        )
        for cache, counts in snap["caches"].items():
            esc = _prom_escape(cache)
            lines.append(
                f'finengine_cache_events_total{{cache="{esc}",result="hit"}} {counts["hits"]}'
            )
            lines.append(
                f'finengine_cache_events_total{{cache="{esc}",result="miss"}} {counts["misses"]}'
            )

        return "\n".join(lines) + "\n"


metrics_registry = MetricsRegistry()


def get_metrics_registry() -> MetricsRegistry:
    """Return the process-wide MetricsRegistry singleton."""
    return metrics_registry


def record_kernel_call(kernel: str, engine: str) -> None:
    """Record a Rust or Python kernel invocation in the global registry."""
    metrics_registry.record_kernel_call(kernel, engine)


def record_cache_event(cache: str, hit: bool) -> None:
    """Record a cache hit or miss in the global registry."""
    metrics_registry.record_cache_event(cache, hit)


def _resolve_request_id(request: Request) -> str:
    raw = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    if raw:
        cleaned = raw.replace("\r", "").replace("\n", "").strip()
        if cleaned:
            return cleaned[:128]
    return uuid.uuid4().hex


def _emit_structured_request_log(
    *,
    level: int,
    request_id: str,
    method: str,
    path: str,
    status: int,
    duration_ms: float,
) -> None:
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "request_id": request_id,
        "method": method,
        "path": path,
        "status": int(status),
        "duration_ms": round(duration_ms, 3),
    }
    logger.log(level, json.dumps(payload, separators=(",", ":")))


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Propagate/generate X-Request-ID, record route telemetry, and log JSON access lines."""

    async def dispatch(self, request: Request, call_next: Callable) -> Any:
        request_id = _resolve_request_id(request)
        request.state.request_id = request_id
        start = time.perf_counter()
        method = request.method
        raw_path = request.url.path

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - start) * 1000.0
            route_obj = request.scope.get("route")
            route_path = getattr(route_obj, "path", "__unmatched__") if route_obj is not None else "__unmatched__"
            metrics_registry.record_request(f"{method} {route_path}", 500, duration_ms)
            _emit_structured_request_log(
                level=logging.ERROR,
                request_id=request_id,
                method=method,
                path=raw_path,
                status=500,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = (time.perf_counter() - start) * 1000.0
        status_code = int(getattr(response, "status_code", 200))
        response.headers["X-Request-ID"] = request_id

        route_obj = request.scope.get("route")
        route_path = getattr(route_obj, "path", "__unmatched__") if route_obj is not None else "__unmatched__"
        metrics_registry.record_request(f"{method} {route_path}", status_code, duration_ms)

        level = logging.ERROR if status_code >= 500 else logging.INFO
        _emit_structured_request_log(
            level=level,
            request_id=request_id,
            method=method,
            path=raw_path,
            status=status_code,
            duration_ms=duration_ms,
        )
        return response
