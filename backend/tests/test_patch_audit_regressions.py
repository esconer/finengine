"""Regression tests verifying backend patch apply & P1/P2 audit fixes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pandas as pd
import pytest
from bfinance.models import CompanyProfile
from pydantic import BaseModel

import main as main_module
from app.api import websocket as ws_mod
from app.core.observability import metrics_registry
from app.services import backtest_service, cache_service
from app.services.analytics_engine import AnalyticsEngine, volatility_forecast_point
from app.services.broker_ws_adapter import KiteTickAdapter
from app.services.cache_service import (
    ProviderUnavailableError,
    RuntimeCacheConfig,
    UnknownTickerError,
    advance_cache_generation,
    clear_service_memos,
)
from app.services.company_data_service import CompanyDataService
from app.services.derivatives_service import DerivativesService
from app.services.equity_research_service import EquityResearchService
from app.services.filings_alerts_service import (
    FilingsAlertsService,
    get_filings_alerts_service,
)
from app.services.market_data_gateway import MarketDataGateway


class _ConcallModel(BaseModel):
    title: str
    date: str


def test_derivatives_payoff_multileg_with_underlying_and_chain_spot(monkeypatch):
    # Multi-leg strategy including option legs (Rust kernel) + underlying leg
    res = DerivativesService.calculate_strategy_payoff(
        spot=24000.0,
        legs=[
            {
                "option_type": "call",
                "side": "short",
                "strike": 24200.0,
                "premium": 150.0,
                "quantity": 1,
                "lot_size": 25,
            },
            {
                "option_type": "underlying",
                "side": "long",
                "strike": 24000.0,
                "premium": 0.0,
                "quantity": 1,
                "lot_size": 25,
            },
        ],
        points=21,
    )
    assert res["legs_count"] == 2
    assert len(res["spot_grid"]) == 21
    assert len(res["expiry_payoff"]) == 21
    assert all(np.isfinite(res["expiry_payoff"]))

    fake_summary = {
        "symbol": "NIFTY",
        "data_status": "live",
        "spot": None,
        "futures": [{"expiry": "2026-12-31", "close": 24150.0}],
        "option_chain": [
            {
                "strike": 24100.0,
                "option_type": "CE",
                "expiry": "2026-12-31",
                "ltp": 180.0,
            },
            {
                "strike": 24100.0,
                "option_type": "PE",
                "expiry": "2026-12-31",
                "ltp": 130.0,
            },
        ],
    }
    monkeypatch.setattr(
        MarketDataGateway,
        "get_derivatives_summary",
        AsyncMock(return_value=fake_summary),
    )
    chain = asyncio.run(DerivativesService.get_option_chain("NIFTY"))
    assert chain["spot"] == pytest.approx(24150.0)
    assert len(chain["calls"]) == 1
    assert len(chain["puts"]) == 1


@pytest.mark.asyncio
async def test_macro_and_mutual_funds_preserve_pascal_and_snake_aliases(
    async_client, monkeypatch
):
    import bfinance as bf

    aum_df = pd.DataFrame(
        [
            {
                "Date": "2026-10-31",
                "Category": "Equity",
                "AUM_Cr": 2500000.0,
                "NetFlow_Cr": 35000.0,
                "Folios": 120000000,
            }
        ]
    )
    fpi_df = pd.DataFrame(
        [
            {
                "Date": "2026-10-31",
                "Equity_Net_Cr": -1200.5,
                "Debt_Net_Cr": 3400.0,
                "Total_Net_Cr": 2199.5,
                "Source": "NSDL",
            }
        ]
    )
    fake_lake = Mock()
    fake_lake.has_local = False
    fake_lake.lake_url = "https://cdn.example.com/lake"
    fake_lake.is_ready.return_value = True
    fake_lake.fpi_monthly_flows.return_value = fpi_df
    monkeypatch.setattr(bf, "amfi_monthly_aum", lambda **kwargs: aum_df)
    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: fake_lake))

    aum_resp = await async_client.get("/api/v1/mutual-funds/aum")
    assert aum_resp.status_code == 200
    aum_body = aum_resp.json()
    assert aum_body["count"] == 1
    assert aum_body["latest"]["AUM_Cr"] == 2500000.0
    assert aum_body["latest"]["aum_cr"] == 2500000.0
    assert aum_body["latest"]["net_flow_cr"] == 35000.0
    assert aum_body["latest"]["category"] == "Equity"

    fpi_resp = await async_client.get("/api/v1/macro/fpi-monthly")
    assert fpi_resp.status_code == 200
    fpi_body = fpi_resp.json()
    assert fpi_body["count"] == 1
    assert fpi_body["latest"]["Equity_Net_Cr"] == -1200.5
    assert fpi_body["latest"]["equity_net_cr"] == -1200.5
    assert fpi_body["latest"]["total_net_cr"] == 2199.5
    assert fpi_body["latest"]["source"] == "NSDL"


@pytest.mark.asyncio
async def test_degraded_and_empty_profile_guards_plus_dict_concalls(monkeypatch):
    # 1. MarketDataGateway must not cache degraded bfinance profiles
    class _FakeBfTicker:
        __module__ = "bfinance.core.ticker"

        def __init__(self, profile, degraded):
            self.profile = profile
            self._profile_degraded = degraded

        def get_profile(self, *, force_refresh: bool = False):
            return self.profile

    degraded_ticker = _FakeBfTicker(
        CompanyProfile(symbol="FAIL", company_id=0, name="FAIL.NS"), True
    )
    prof = MarketDataGateway.get_profile_sync("FAIL.NS", ticker_obj=degraded_ticker)
    assert prof.company_id == 0
    assert len(MarketDataGateway._profile_cache) == 0

    # 2. EquityResearchService distinguishes degraded outage (503) vs company_id==0 not-found (404)
    er = EquityResearchService()
    with patch("app.services.equity_research_service.bf.Ticker", return_value=degraded_ticker):
        with pytest.raises(ProviderUnavailableError):
            await er.get_full_profile("FAIL.NS")
        with pytest.raises(ProviderUnavailableError):
            await er.get_concalls("FAIL.NS")

    empty_ticker = SimpleNamespace(
        _profile_degraded=False,
        profile=CompanyProfile(
            symbol="NOPE",
            company_id=0,
            name="NOPE.NS",
            concalls=[],
        ),
    )
    with patch("app.services.equity_research_service.bf.Ticker", return_value=empty_ticker):
        with pytest.raises(UnknownTickerError):
            await er.get_full_profile("NOPE.NS")

    # 3. EquityResearchService.get_concalls supports dict items alongside BaseModel
    mixed_ticker = SimpleNamespace(
        _profile_degraded=False,
        profile=CompanyProfile(symbol="TCS", company_id=123, name="TCS"),
    )
    mixed_profile = SimpleNamespace(
        concalls=[
            {"title": "Q2 Dict Concall", "date": "2026-10-15"},
            _ConcallModel(title="Q1 Model Concall", date="2026-07-15"),
        ]
    )
    with (
        patch("app.services.equity_research_service.bf.Ticker", return_value=mixed_ticker),
        patch.object(MarketDataGateway, "get_profile_sync", return_value=mixed_profile),
    ):
        concalls = await er.get_concalls("TCS.NS")
    assert concalls == [
        {"title": "Q2 Dict Concall", "date": "2026-10-15"},
        {"title": "Q1 Model Concall", "date": "2026-07-15"},
    ]

    # 4. CompanyDataService treats _profile_degraded / empty company_id==0 as unavailable and falls back
    cds = CompanyDataService()
    with (
        patch("bfinance.Ticker", return_value=degraded_ticker),
        patch.object(
            cds,
            "_fetch_yf_ticker_info",
            create=True,
        ),
        patch(
            "yfinance.Ticker",
            return_value=SimpleNamespace(info={"longName": "Fallback Ltd", "currentPrice": 123.0}),
        ),
    ):
        fund = await cds.get_fundamentals("FAIL.NS")
    assert fund is not None
    assert fund["source"] != "bfinance"


def test_filings_cache_generation_toggle_deals_symbol_and_clear_service_memos(tmp_path):
    calls = {"deals": 0}

    def fake_deals():
        calls["deals"] += 1
        return [{"Date": "2026-11-01", "Symbol": "INFY", "DealType": "BULK", "Price": 1800.0}]

    fake_bf = SimpleNamespace(
        lake=SimpleNamespace(default_lake=lambda: SimpleNamespace(deals=fake_deals))
    )
    svc = FilingsAlertsService(db_path=tmp_path / "alerts.db", bfinance_loader=lambda: fake_bf)

    # Matches uppercase "Symbol" and caches under current generation
    rows1 = svc.get_bulk_block_deals(ticker="INFY.NS", limit=10)
    rows2 = svc.get_bulk_block_deals(ticker="INFY.NS", limit=10)
    assert len(rows1) == 1
    assert rows1[0]["Symbol"] == "INFY"
    assert rows2 == rows1
    assert calls["deals"] == 1

    # Advancing cache generation invalidates FilingsAlertsService cache
    advance_cache_generation("test_filings_purge")
    svc.get_bulk_block_deals(ticker="INFY.NS", limit=10)
    assert calls["deals"] == 2

    # Disabling runtime cache bypasses FilingsAlertsService cache
    prev_snapshot = cache_service._RUNTIME_CONFIG_SNAPSHOT
    try:
        cache_service._RUNTIME_CONFIG_SNAPSHOT = RuntimeCacheConfig(
            ttl_minutes=60, enabled=False, fingerprint="60:false"
        )
        svc.get_bulk_block_deals(ticker="INFY.NS", limit=10)
        svc.get_bulk_block_deals(ticker="INFY.NS", limit=10)
        assert calls["deals"] == 4
    finally:
        cache_service._RUNTIME_CONFIG_SNAPSHOT = prev_snapshot

    # clear_service_memos clears gateway, derivatives, filings, and observability metrics
    MarketDataGateway._profile_cache[("X", "lake_first")] = (0.0, 0, object())
    DerivativesService._chain_cache[("NIFTY", "", 0.065, 1, 1)] = (0.0, 0, 60.0, {})
    get_filings_alerts_service()._feed_cache[("k",)] = (0.0, 60.0, 0, [])
    metrics_registry.record_request("GET /health", 200, 1.0)
    cleared = clear_service_memos()
    assert {"market_data_gateway", "derivatives_chain", "filings_alerts", "observability_metrics"} <= set(cleared)
    assert len(MarketDataGateway._profile_cache) == 0
    assert len(DerivativesService._chain_cache) == 0
    assert len(get_filings_alerts_service()._feed_cache) == 0
    assert metrics_registry.snapshot()["routes"] == {}


@pytest.mark.asyncio
async def test_egarch_garch_fallback_reports_honest_model_and_method(monkeypatch):
    rng = np.random.default_rng(11)
    returns = pd.Series(rng.normal(0.0005, 0.015, size=120))

    real_vfp = AnalyticsEngine._forecast_variance_path

    def zero_egarch_then_real_garch(forecast, h, *, simulated=False):
        path = real_vfp(forecast, h, simulated=simulated)
        # Force both EGARCH simulated / retry paths to look non-positive so fallback triggers
        if simulated or (len(path) == 3 and np.any(path > 0)):
            return path
        return path

    # Patch specifically inside analytics_engine so EGARCH returns <=0 while GARCH fallback returns valid variance
    call_count = {"n": 0}

    def scripted_vfp(forecast, h, *, simulated=False):
        call_count["n"] += 1
        if call_count["n"] <= 2:
            return np.zeros(h, dtype=float)
        return real_vfp(forecast, h, simulated=simulated)

    monkeypatch.setattr(
        AnalyticsEngine, "_forecast_variance_path", staticmethod(scripted_vfp)
    )

    point = volatility_forecast_point(returns, "EGARCH", 3)
    assert point["model"] == "GARCH"
    assert point["requested_model"] == "EGARCH"
    assert point["fallback_used"] is True
    assert point["forecast_method"] == "analytic"
    assert point["simulated"] is False

    call_count["n"] = 0
    engine = AnalyticsEngine()
    payload = await engine.forecast_volatility(returns, model="EGARCH", horizon=3)
    assert payload["model"] == "GARCH"
    assert payload["requested_model"] == "EGARCH"
    assert payload["fallback_used"] is True
    assert payload["model_params"]["type"] == "GARCH"
    assert payload["model_params"]["forecast_method"] == "analytic"
    assert payload["model_params"]["simulations"] is None
    assert payload["model_params"]["random_state"] is None


def test_pit_backtest_masks_inactive_nan_and_exited_constituents():
    rng = np.random.default_rng(77)
    n_days = 100
    dates = pd.bdate_range("2025-01-01", periods=n_days)
    rets = pd.DataFrame(
        {
            "TCS.NS": rng.normal(0.0005, 0.01, size=n_days),
            # INFY exits mid-chunk at bar 50
            "INFY.NS": rng.normal(0.0004, 0.011, size=n_days),
            # NEWCO enters at bar 65 (after rebalance at 60)
            "NEWCO.NS": rng.normal(0.0010, 0.012, size=n_days),
        },
        index=dates,
    )
    res = backtest_service.run_walk_forward_backtest(
        rets,
        strategy="equal_weight",
        lookback_days=20,
        rebalance_freq_days=20,
        pit_constituents={
            "TCS.NS": (dates[0], None),
            "INFY.NS": (dates[0], dates[49]),
            "NEWCO.NS": (dates[65], None),
        },
    )
    assert res["pit_integrity"]["pit_filtered"] is True
    assert len(res["equity_curve"]) == n_days - 20
    assert all(np.isfinite(pt["strategy"]) and np.isfinite(pt["benchmark"]) for pt in res["equity_curve"])


@pytest.mark.asyncio
async def test_kite_adapter_integer_tokens_and_lifespan_cancels_broker_task():
    adapter = KiteTickAdapter(token="secret", token_map={738561: "RELIANCE.NS"})
    captured_payloads = []

    async def fake_stream(url, headers, subscribe_payload, stop_event=None):
        captured_payloads.append(subscribe_payload)
        if False:
            yield  # pragma: no cover

    with patch.object(adapter, "_stream_json_websocket", side_effect=fake_stream):
        ticks = [t async for t in adapter.stream_ticks(["RELIANCE.NS", "UNMAPPED.NS", "2885633"])]
    assert ticks == []
    assert captured_payloads == [{"a": "subscribe", "v": [738561, 2885633]}]

    # Test lifespan cancels both update_task and broker_stream_task
    fake_update = asyncio.create_task(asyncio.sleep(60))
    fake_broker = asyncio.create_task(asyncio.sleep(60))
    ws_mod.update_task = fake_update
    ws_mod.broker_stream_task = fake_broker

    with (
        patch.object(main_module, "init_db", AsyncMock()),
        patch.object(main_module, "close_db_connections", AsyncMock()),
        patch.object(main_module.lake_scheduler, "start", AsyncMock()),
        patch.object(main_module.lake_scheduler, "stop", AsyncMock()),
        patch.object(main_module.backup_scheduler, "start", AsyncMock()),
        patch.object(main_module.backup_scheduler, "stop", AsyncMock()),
    ):
        async with main_module.lifespan(main_module.app):
            pass

    assert fake_update.cancelled()
    assert fake_broker.cancelled()
    ws_mod.update_task = None
    ws_mod.broker_stream_task = None


@pytest.mark.asyncio
async def test_observability_404_cardinality_and_sync_error_sanitization(
    async_client, monkeypatch
):
    metrics_registry.reset()
    r1 = await async_client.get("/does-not-exist-alpha-111")
    r2 = await async_client.get("/does-not-exist-beta-222")
    assert r1.status_code == 404
    assert r2.status_code == 404
    routes = metrics_registry.snapshot()["routes"]
    assert "GET __unmatched__" in routes
    assert routes["GET __unmatched__"]["count"] == 2
    assert "GET /does-not-exist-alpha-111" not in routes
    assert "GET /does-not-exist-beta-222" not in routes

    monkeypatch.setattr(
        MarketDataGateway,
        "sync_lake",
        AsyncMock(side_effect=RuntimeError("https://user:secret@internal/fail")),
    )
    sync_resp = await async_client.post("/api/v1/data/sync", json={"profile": "core_no_fo"})
    assert sync_resp.status_code == 502
    assert sync_resp.json()["detail"] == "Lake sync failed: RuntimeError"
    assert "secret" not in sync_resp.text
