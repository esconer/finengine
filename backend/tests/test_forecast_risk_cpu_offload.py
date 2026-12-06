"""`/analytics/forecast-risk` must run its refit band through `_run_cpu`.

Behavioural proofs for bounded CPU offloading, concurrent request responsiveness,
worker-thread execution, and refit determinism.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pandas as pd
import pytest

from app.api import analytics as analytics_mod
from app.api.analytics import get_forecast_risk
from app.services.analytics_engine import (
    UNCERTAINTY_BOOTSTRAP_SEED,
    AnalyticsEngine,
    volatility_forecast_statistics,
)

TICKERS = ("AAA.NS", "BBB.NS", "CCC.NS")
OBSERVATIONS = 60
MODEL = "GARCH"
HORIZON = 1
TEST_RESAMPLES = 60
BUDGET_GUARD_SECONDS = 3.0
RELEASE_GUARD_SECONDS = 15.0


def _prices(seed: int = 3, tickers=TICKERS, observations: int = OBSERVATIONS):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=observations)
    out = {}
    for ticker in tickers:
        walk = np.cumsum(rng.normal(0.0003, 0.010, observations))
        out[ticker] = pd.Series(100.0 * np.exp(walk), index=dates)
    return out


def _allocation(tickers=TICKERS):
    return list(tickers), {t: 1.0 / len(tickers) for t in tickers}


async def _route_payload(*, engine=None, model: str = MODEL, horizon: int = HORIZON):
    series = _prices()

    async def allocation(_tickers, _db):
        return _allocation()

    engine = engine or AnalyticsEngine()
    with patch("app.api.analytics.resolve_allocation", side_effect=allocation), \
         patch("app.api.analytics._fetch_price_series_dict",
               new=AsyncMock(return_value=series)):
        return await get_forecast_risk(
            model=model, horizon=horizon, tickers=",".join(TICKERS),
            start=series[TICKERS[0]].index[0].date(),
            end=series[TICKERS[0]].index[-1].date(),
            db=Mock(), data_service=Mock(), analytics_engine=engine,
        )


def _portfolio_block(payload: dict) -> dict:
    return payload["precision"]["estimated_statistics"]["portfolio"]


def _park_refit(monkeypatch) -> dict:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    released = threading.Event()
    wait_outcome: list[bool] = []
    state = {"count": 0, "thread": None}
    real = analytics_mod.volatility_forecast_statistics

    def parked(*args, **kwargs):
        if state["count"] == 0:
            state["count"] = 1
            state["thread"] = threading.get_ident()
            loop.call_soon_threadsafe(entered.set)
            wait_outcome.append(released.wait(RELEASE_GUARD_SECONDS))
        return real(*args, **kwargs)

    monkeypatch.setattr(analytics_mod, "volatility_forecast_statistics", parked)
    return {
        "entered": entered,
        "released": released,
        "wait_outcome": wait_outcome,
        "thread": state,
    }


@pytest.fixture
def fast_resamples(monkeypatch):
    monkeypatch.setattr(
        analytics_mod, "FORECAST_PORTFOLIO_REFIT_RESAMPLES", TEST_RESAMPLES
    )


@pytest.mark.asyncio
async def test_the_refit_band_waits_for_the_shared_per_loop_cpu_budget(
    monkeypatch, fast_resamples
):
    """Refit bootstrap must queue behind the module's per-loop CPU semaphore."""
    park = _park_refit(monkeypatch)
    semaphore = analytics_mod._cpu_semaphore()
    assert semaphore is analytics_mod._cpu_semaphore()
    await semaphore.acquire()
    await semaphore.acquire()

    task = asyncio.create_task(_route_payload())
    entered_while_spent = False
    try:
        await asyncio.wait_for(park["entered"].wait(), BUDGET_GUARD_SECONDS)
        entered_while_spent = True
    except asyncio.TimeoutError:
        pass
    assert entered_while_spent is False
    assert not task.done()
    park["released"].set()
    semaphore.release()
    semaphore.release()
    payload = await asyncio.wait_for(task, RELEASE_GUARD_SECONDS * 4)

    assert park["wait_outcome"] == [True]
    assert _portfolio_block(payload)["status"] == "computed"


@pytest.mark.asyncio
async def test_a_concurrent_request_is_served_while_the_refit_band_recomputes(
    async_client, monkeypatch, fast_resamples
):
    park = _park_refit(monkeypatch)
    health: dict[str, object] = {}

    async def concurrent_health() -> None:
        await park["entered"].wait()
        response = await async_client.get("/api/v1/health")
        health["status_code"] = response.status_code
        health["body"] = response.json()
        park["released"].set()

    other = asyncio.create_task(concurrent_health())
    try:
        payload = await _route_payload()
    finally:
        park["released"].set()
        await other

    assert park["wait_outcome"] == [True]
    assert health.get("status_code") == 200, health
    assert health["body"]["status"] == "healthy", health
    assert _portfolio_block(payload)["status"] == "computed"


@pytest.mark.asyncio
async def test_no_refit_band_runs_on_the_event_loop_thread(
    monkeypatch, fast_resamples
):
    park = _park_refit(monkeypatch)
    park["released"].set()
    loop_thread = threading.get_ident()

    payload = await _route_payload()

    assert _portfolio_block(payload)["status"] == "computed"
    assert park["thread"]["thread"] is not None
    assert park["thread"]["thread"] != loop_thread


def test_the_refit_statistic_is_deterministic_across_calls():
    rng = np.random.default_rng(11)
    block = rng.normal(0.0003, 0.01, (90, 4, 1))
    statistic = volatility_forecast_statistics(MODEL, HORIZON)
    first = {k: np.asarray(v).tolist() for k, v in statistic(block).items()}
    second = {k: np.asarray(v).tolist() for k, v in statistic(block).items()}
    assert first == second
    assert np.isfinite(first["volatility_forecast"]).any()


@pytest.mark.asyncio
async def test_the_published_band_names_the_seed_its_draws_came_from(fast_resamples):
    payload = await _route_payload()
    block = _portfolio_block(payload)

    assert block["resample_seed"] == UNCERTAINTY_BOOTSTRAP_SEED
    assert block["block_size"] > 0
