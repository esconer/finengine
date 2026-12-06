"""In-process local data-lake refresh scheduler with coalescing and test-env guard."""

from __future__ import annotations

import asyncio
import inspect
import os
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from app.services.filings_alerts_service import scrub_non_finite
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

RefreshHook = Callable[[Optional[List[str]]], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_scheduler_disabled_by_env() -> bool:
    """Return True during pytest runs or when explicitly disabled via env."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return True
    raw = os.getenv("FINENGINE_DISABLE_LAKE_SCHEDULER", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _default_interval_minutes() -> int:
    raw = os.getenv("FINENGINE_LAKE_REFRESH_INTERVAL_MINUTES", "60").strip()
    try:
        parsed = int(raw)
        return max(1, parsed)
    except ValueError:
        return 60


def _default_lake_refresh_sync(datasets: Optional[List[str]] = None) -> Dict[str, Any]:
    """Check bfinance default_lake() health and reload local Parquet catalog."""
    try:
        import bfinance as bf  # type: ignore[import-untyped]
    except Exception as exc:
        return {
            "lake_ready": False,
            "datasets_refreshed": [],
            "status": "degraded",
            "error": f"bfinance unavailable: {type(exc).__name__}",
        }

    try:
        lake_mod = getattr(bf, "lake", None)
        default_lake_fn = getattr(lake_mod, "default_lake", None)
        if not callable(default_lake_fn):
            return {
                "lake_ready": False,
                "datasets_refreshed": [],
                "status": "degraded",
                "error": "bfinance.lake.default_lake unavailable",
            }

        lake = default_lake_fn()
        reload_fn = getattr(lake, "reload", None)
        if callable(reload_fn):
            reload_fn()

        health_fn = getattr(lake, "health", None)
        health: Dict[str, Any] = {}
        if callable(health_fn):
            raw_health = health_fn()
            if isinstance(raw_health, dict):
                health = scrub_non_finite(raw_health)

        has_local = bool(getattr(lake, "has_local", False))
        lake_ready = bool(health.get("ready", health.get("ok", has_local)))

        if datasets:
            refreshed = [str(d).strip() for d in datasets if str(d).strip()]
        else:
            raw_datasets = health.get("datasets") or health.get("tables") or []
            if isinstance(raw_datasets, dict):
                refreshed = sorted(str(k) for k in raw_datasets.keys())
            elif isinstance(raw_datasets, list):
                refreshed = [str(d) for d in raw_datasets]
            else:
                refreshed = []

        return {
            "lake_ready": lake_ready,
            "datasets_refreshed": refreshed,
            "status": "ok" if lake_ready else "degraded",
            "error": None if lake_ready else "local lake not initialized",
        }
    except Exception as exc:
        logger.warning("Lake refresh check failed: %s", type(exc).__name__)
        return {
            "lake_ready": False,
            "datasets_refreshed": [],
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


class LakeRefreshScheduler:
    """Lightweight asyncio background scheduler for local bfinance lake refreshes."""

    def __init__(
        self,
        *,
        interval_minutes: Optional[int] = None,
        refresh_fn: Optional[RefreshHook] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        self._explicit_enabled = enabled
        self.interval_minutes: int = max(
            1,
            int(interval_minutes) if interval_minutes is not None else _default_interval_minutes(),
        )
        self._refresh_fn = refresh_fn

        self.last_run_at: Optional[str] = None
        self.last_status: str = "idle"
        self.last_error: Optional[str] = None
        self.datasets_refreshed: List[str] = []
        self.lake_ready: bool = False
        self.is_running: bool = False

        self._lock: Optional[asyncio.Lock] = None
        self._active_refresh: Optional[asyncio.Task[Dict[str, Any]]] = None
        self._loop_task: Optional[asyncio.Task[None]] = None

    @property
    def enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return bool(self._explicit_enabled)
        return not is_scheduler_disabled_by_env()

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def get_status(self) -> Dict[str, Any]:
        return scrub_non_finite(
            {
                "enabled": self.enabled,
                "interval_minutes": self.interval_minutes,
                "last_run_at": self.last_run_at,
                "last_status": self.last_status,
                "last_error": self.last_error,
                "datasets_refreshed": list(self.datasets_refreshed),
                "lake_ready": self.lake_ready,
                "is_running": self.is_running,
                "loop_active": bool(self._loop_task is not None and not self._loop_task.done()),
            }
        )

    async def _execute_refresh(self, datasets: Optional[List[str]]) -> Dict[str, Any]:
        self.is_running = True
        try:
            if self._refresh_fn is not None:
                outcome = self._refresh_fn(datasets)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                payload = outcome if isinstance(outcome, dict) else {}
            else:
                payload = await asyncio.to_thread(_default_lake_refresh_sync, datasets)

            cleaned = scrub_non_finite(payload) if isinstance(payload, dict) else {}
            self.last_run_at = _utc_now_iso()
            self.lake_ready = bool(cleaned.get("lake_ready", False))
            raw_datasets = cleaned.get("datasets_refreshed")
            if isinstance(raw_datasets, list):
                self.datasets_refreshed = [str(d) for d in raw_datasets]
            elif datasets:
                self.datasets_refreshed = [str(d) for d in datasets]
            else:
                self.datasets_refreshed = []

            self.last_status = str(cleaned.get("status") or ("ok" if self.lake_ready else "degraded"))
            err = cleaned.get("error")
            self.last_error = str(err) if err is not None else None
        except Exception as exc:
            self.last_run_at = _utc_now_iso()
            self.lake_ready = False
            self.last_status = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.error("Lake refresh hook raised %s", type(exc).__name__)
        finally:
            self.is_running = False

        return self.get_status()

    def _on_refresh_done(self, task: asyncio.Task[Dict[str, Any]]) -> None:
        if self._active_refresh is task:
            self._active_refresh = None

    async def trigger_refresh(self, datasets: Optional[List[str]] = None) -> Dict[str, Any]:
        """Run a non-blocking refresh; overlapping triggers coalesce onto the active run."""
        active = self._active_refresh
        if active is not None and not active.done():
            result = await asyncio.shield(active)
            return {**result, "coalesced": True}

        async with self._get_lock():
            active = self._active_refresh
            if active is not None and not active.done():
                coalesced = True
                task = active
            else:
                coalesced = False
                task = asyncio.create_task(self._execute_refresh(datasets))
                self._active_refresh = task
                task.add_done_callback(self._on_refresh_done)

        try:
            result = await asyncio.shield(task)
            return {**result, "coalesced": coalesced}
        finally:
            if not coalesced and self._active_refresh is task and task.done():
                self._active_refresh = None

    async def _run_loop(self) -> None:
        interval_seconds = self.interval_minutes * 60
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    await self.trigger_refresh()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.last_status = "error"
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning("Periodic lake refresh loop error: %s", type(exc).__name__)
        except asyncio.CancelledError:
            raise

    async def start(self) -> bool:
        """Start background refresh loop unless disabled (e.g., under pytest)."""
        if not self.enabled:
            logger.info("LakeRefreshScheduler disabled by configuration or test environment")
            return False
        if self._loop_task is not None and not self._loop_task.done():
            return True
        self._loop_task = asyncio.create_task(self._run_loop())
        logger.info("LakeRefreshScheduler started (interval=%dm)", self.interval_minutes)
        return True

    async def stop(self) -> None:
        """Cancel background loop and any active refresh cleanly."""
        if self._loop_task is not None:
            if not self._loop_task.done():
                self._loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._loop_task
            self._loop_task = None

        if self._active_refresh is not None:
            if not self._active_refresh.done():
                self._active_refresh.cancel()
                with suppress(asyncio.CancelledError):
                    await self._active_refresh
            self._active_refresh = None

        self.is_running = False


lake_scheduler = LakeRefreshScheduler()


def get_lake_scheduler() -> LakeRefreshScheduler:
    """Return the process-wide LakeRefreshScheduler singleton."""
    return lake_scheduler
