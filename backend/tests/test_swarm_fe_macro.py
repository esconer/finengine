"""Unit and FastAPI ASGI tests for FE-BE-MACRO (bfinance v3 FX, macro rates, AMFI AUM, FPI flows, remote Lake)."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import bfinance as bf
import numpy as np
import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient

from app.services.currency_service import (
    FALLBACK_USD_INR,
    CurrencyConversionService,
    coerce_live_fx_rate,
)
from app.services.market_data_gateway import MarketDataGateway
from main import app


# ===========================================================================
# 1. Remote-Lake gating via is_ready() / lake_url
# ===========================================================================


@pytest.mark.asyncio
async def test_remote_lake_is_ready_enables_index_rf_and_fii_dii(monkeypatch) -> None:
    """Remote-only Lake (has_local=False, is_ready()=True) must serve index, RF, and FII/DII."""
    dates = pd.date_range("2025-01-01", periods=3, freq="B")
    idx_df = pd.DataFrame({"Close": [24000.0, 24100.0, 24250.0]}, index=dates)
    rf_df = pd.DataFrame({"RF": [0.00018, 0.00018, 0.00018]}, index=dates)
    fii_df = pd.DataFrame({"Date": dates, "FII_Net": [1200.5, -350.0, 800.0]})

    class _RemoteLake:
        has_local = False
        lake_url = "https://cdn.example.com/lake"

        def is_ready(self) -> bool:
            return True

        def index_history(self, name, *, start=None, end=None):
            return idx_df

        def factor_returns(self):
            return rf_df

        def fii_dii_flows(self, *, start=None):
            return fii_df

    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: _RemoteLake()))

    hist = await MarketDataGateway.get_index_history("NIFTY 50")
    assert len(hist) == 3
    assert float(hist["Close"].iloc[-1]) == 24250.0

    rf = await MarketDataGateway.get_latest_risk_free_rate()
    assert rf is not None
    assert 0.05 <= rf <= 0.08

    flows = await MarketDataGateway.get_fii_dii_flows(lookback_days=10)
    assert len(flows) == 3


@pytest.mark.asyncio
async def test_lake_not_ready_returns_empty_safely(monkeypatch) -> None:
    """When Lake is_ready() returns False, gateway degrades cleanly to empty/None."""

    class _UnavailableLake:
        has_local = False
        lake_url = None

        def is_ready(self) -> bool:
            return False

        def index_history(self, *args, **kwargs):
            raise AssertionError("should not be called when not ready")

        def factor_returns(self):
            raise AssertionError("should not be called when not ready")

        def fii_dii_flows(self, *args, **kwargs):
            raise AssertionError("should not be called when not ready")

        def fpi_monthly_flows(self, *args, **kwargs):
            raise AssertionError("should not be called when not ready")

    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: _UnavailableLake()))

    assert (await MarketDataGateway.get_index_history("NIFTY 50")).empty
    assert (await MarketDataGateway.get_latest_risk_free_rate()) is None
    assert (await MarketDataGateway.get_fii_dii_flows()).empty
    assert (await MarketDataGateway.get_fpi_monthly_flows()) == []


# ===========================================================================
# 2. Gateway v3 datasets & NaN/Inf scrubbing
# ===========================================================================


@pytest.mark.asyncio
async def test_gateway_fx_and_macro_rates_scrub_non_finite(monkeypatch) -> None:
    fx_df = pd.DataFrame(
        {
            "USDINR": [84.12, float("nan")],
            "EURINR": [91.50, float("inf")],
            "GBPINR": [107.25, float("-inf")],
            "JPYINR": [0.56, 0.57],
            "Source": ["Frankfurter/ECB", "Frankfurter/ECB"],
        },
        index=pd.to_datetime(["2025-01-10", "2025-01-13"]),
    )
    fx_df.index.name = "Date"

    macro_df = pd.DataFrame(
        {
            "India10Y_Pct": [6.85, float("nan")],
            "IndiaShortRate_Pct": [6.40, float("inf")],
            "RBIRepo_Pct": [6.50, 6.25],
            "IndiaCPI_Index": [190.2, float("-inf")],
            "Source": ["FRED", "FRED"],
        },
        index=pd.to_datetime(["2025-01-31", "2025-02-28"]),
    )
    macro_df.index.name = "Date"

    monkeypatch.setattr(bf, "fx_rates", lambda *, start=None, end=None: fx_df)
    monkeypatch.setattr(bf, "macro_rates", lambda *, start=None, end=None: macro_df)

    fx_records = await MarketDataGateway.get_fx_rates(start="2025-01-01", end="2025-01-31")
    assert len(fx_records) == 2
    assert fx_records[0] == {
        "date": "2025-01-10",
        "usdinr": 84.12,
        "eurinr": 91.5,
        "gbpinr": 107.25,
        "jpyinr": 0.56,
        "source": "Frankfurter/ECB",
    }
    assert fx_records[1]["usdinr"] is None
    assert fx_records[1]["eurinr"] is None
    assert fx_records[1]["gbpinr"] is None
    assert fx_records[1]["jpyinr"] == 0.57

    macro_records = await MarketDataGateway.get_macro_rates()
    assert len(macro_records) == 2
    assert macro_records[0]["india_10y_pct"] == 6.85
    assert macro_records[0]["rbi_repo_pct"] == 6.5
    assert macro_records[1]["india_10y_pct"] is None
    assert macro_records[1]["india_short_rate_pct"] is None
    assert macro_records[1]["india_cpi_index"] is None
    assert macro_records[1]["rbi_repo_pct"] == 6.25


@pytest.mark.asyncio
async def test_gateway_amfi_aum_and_fpi_monthly_flows(monkeypatch) -> None:
    captured_aum: dict = {}

    def _fake_aum(start=None, end=None, category=None):
        captured_aum.update({"start": start, "end": end, "category": category})
        return pd.DataFrame(
            {
                "Month": pd.to_datetime(["2025-01-31"]),
                "Category": ["Equity Oriented"],
                "AUM_Cr": [2950000.5],
                "NetInflow_Cr": [np.nan],
            }
        )

    class _LakeWithFpi:
        has_local = False
        lake_url = "https://cdn.example.com/lake"

        def fpi_monthly_flows(self, *, start=None, end=None):
            df = pd.DataFrame(
                {
                    "EquityNet_Cr": [-12500.0, float("inf")],
                    "DebtNet_Cr": [4200.5, 3100.0],
                },
                index=pd.to_datetime(["2025-01-31", "2025-02-28"]),
            )
            df.index.name = "Date"
            return df

    monkeypatch.setattr(bf, "amfi_monthly_aum", _fake_aum)
    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: _LakeWithFpi()))

    aum_rows = await MarketDataGateway.get_amfi_monthly_aum(
        start=date(2025, 1, 1), end=date(2025, 1, 31), category="Equity"
    )
    assert captured_aum == {
        "start": date(2025, 1, 1),
        "end": date(2025, 1, 31),
        "category": "Equity",
    }
    assert len(aum_rows) == 1
    assert aum_rows[0]["Month"] == "2025-01-31"
    assert aum_rows[0]["AUM_Cr"] == 2950000.5
    assert aum_rows[0]["NetInflow_Cr"] is None

    fpi_rows = await MarketDataGateway.get_fpi_monthly_flows()
    assert len(fpi_rows) == 2
    assert fpi_rows[0]["Date"] == "2025-01-31"
    assert fpi_rows[0]["EquityNet_Cr"] == -12500.0
    assert fpi_rows[1]["EquityNet_Cr"] is None
    assert fpi_rows[1]["DebtNet_Cr"] == 3100.0


# ===========================================================================
# 3. CurrencyConversionService: bfinance primary -> yfinance -> fallback + historical
# ===========================================================================


@pytest.mark.asyncio
async def test_currency_service_prefers_bf_fx_rates_for_major_inr_pairs(monkeypatch) -> None:
    fx_df = pd.DataFrame(
        {
            "USDINR": [84.50],
            "EURINR": [91.20],
            "GBPINR": [107.80],
            "JPYINR": [0.55],
            "Source": ["Frankfurter/ECB"],
        },
        index=pd.to_datetime(["2025-03-10"]),
    )
    fx_df.index.name = "Date"
    monkeypatch.setattr(bf, "fx_rates", lambda *, start=None, end=None: fx_df)

    svc = CurrencyConversionService()
    usd_rate = await svc.get_exchange_rate("USD", "INR")
    assert float(usd_rate) == pytest.approx(84.50)
    assert usd_rate.provenance == "live"
    assert usd_rate.source == "bfinance_fx_rates"
    assert usd_rate.is_fallback is False
    numeric, meta = coerce_live_fx_rate(usd_rate)
    assert numeric == pytest.approx(84.50)
    assert meta["source"] == "bfinance_fx_rates"

    eur_rate = await svc.get_exchange_rate("EUR", "INR")
    assert float(eur_rate) == pytest.approx(91.20)

    gbp_rate = await svc.get_exchange_rate("GBP", "INR")
    assert float(gbp_rate) == pytest.approx(107.80)

    inr_to_jpy = await svc.get_exchange_rate("INR", "JPY")
    assert float(inr_to_jpy) == pytest.approx(1.0 / 0.55)


@pytest.mark.asyncio
async def test_currency_service_falls_back_to_yfinance_then_static(monkeypatch) -> None:
    def _bf_fail(*, start=None, end=None):
        raise RuntimeError("lake down")

    monkeypatch.setattr(bf, "fx_rates", _bf_fail)

    class _FakeTicker:
        fast_info = SimpleNamespace(last_price=85.25)

    svc = CurrencyConversionService()
    with patch("yfinance.Ticker", return_value=_FakeTicker()):
        rate = await svc.get_exchange_rate("USD", "INR")
    assert float(rate) == pytest.approx(85.25)
    assert rate.provenance == "live"
    assert rate.source == "yfinance"

    svc2 = CurrencyConversionService()
    with patch("yfinance.Ticker", side_effect=RuntimeError("yf down")):
        fb = await svc2.get_exchange_rate("USD", "INR")
    assert float(fb) == pytest.approx(FALLBACK_USD_INR)
    assert fb.is_fallback is True
    assert fb.provenance == "fallback"
    assert fb.source == "fallback_constant"


@pytest.mark.asyncio
async def test_currency_service_historical_inr_fx_lookup(monkeypatch) -> None:
    hist_df = pd.DataFrame(
        {
            "USDINR": [82.80, 82.95],
            "EURINR": [89.40, 89.75],
            "GBPINR": [104.50, 105.10],
            "JPYINR": [0.55, 0.56],
        },
        index=pd.to_datetime(["2024-02-28", "2024-03-01"]),
    )
    hist_df.index.name = "Date"
    monkeypatch.setattr(bf, "fx_rates", lambda *, start=None, end=None: hist_df)

    svc = CurrencyConversionService()
    eur_hist = await svc.get_historical_exchange_rate("EUR", "INR", datetime(2024, 3, 1))
    assert eur_hist is not None
    assert float(eur_hist) == pytest.approx(89.75)
    assert eur_hist.provenance == "historical"
    assert eur_hist.source == "bfinance_fx_rates"

    inr_usd = await svc.get_historical_exchange_rate("INR", "USD", "2024-03-01")
    assert inr_usd is not None
    assert float(inr_usd) == pytest.approx(1.0 / 82.95)

    with pytest.raises(ValueError):
        await svc.get_historical_exchange_rate("GBP", "JPY", "2024-03-01")

    monkeypatch.setattr(bf, "fx_rates", lambda *, start=None, end=None: pd.DataFrame())
    assert (await svc.get_historical_exchange_rate("USD", "INR", "2024-03-01")) is None


# ===========================================================================
# 4. FastAPI ASGI route tests (/api/v1/macro/* and /api/v1/mutual-funds/aum)
# ===========================================================================


@pytest.mark.asyncio
async def test_macro_and_mutual_fund_aum_asgi_endpoints(monkeypatch) -> None:
    fx_df = pd.DataFrame(
        {
            "USDINR": [84.1, 84.3],
            "EURINR": [91.0, float("nan")],
            "GBPINR": [107.0, 107.4],
            "JPYINR": [0.55, 0.56],
            "Source": ["Frankfurter/ECB", "Frankfurter/ECB"],
        },
        index=pd.to_datetime(["2025-01-10", "2025-01-13"]),
    )
    fx_df.index.name = "Date"

    macro_df = pd.DataFrame(
        {
            "India10Y_Pct": [6.80],
            "IndiaShortRate_Pct": [6.35],
            "RBIRepo_Pct": [6.50],
            "IndiaCPI_Index": [191.0],
            "Source": ["FRED"],
        },
        index=pd.to_datetime(["2025-01-31"]),
    )
    macro_df.index.name = "Date"

    aum_df = pd.DataFrame(
        {
            "Month": pd.to_datetime(["2025-01-31"]),
            "Category": ["Equity Oriented"],
            "AUM_Cr": [3000000.0],
        }
    )

    class _FakeLake:
        has_local = True
        lake_url = None

        def fpi_monthly_flows(self, *, start=None, end=None):
            df = pd.DataFrame(
                {"EquityNet_Cr": [5400.25], "DebtNet_Cr": [1200.0]},
                index=pd.to_datetime(["2025-01-31"]),
            )
            df.index.name = "Date"
            return df

    monkeypatch.setattr(bf, "fx_rates", lambda *, start=None, end=None: fx_df)
    monkeypatch.setattr(bf, "macro_rates", lambda *, start=None, end=None: macro_df)
    monkeypatch.setattr(bf, "amfi_monthly_aum", lambda start=None, end=None, category=None: aum_df)
    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: _FakeLake()))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_fx = await client.get("/api/v1/macro/fx?start=2025-01-01&end=2025-01-31")
        assert r_fx.status_code == 200
        fx_body = r_fx.json()
        assert fx_body["count"] == 2
        assert fx_body["latest"]["date"] == "2025-01-13"
        assert fx_body["latest"]["eurinr"] is None
        assert fx_body["records"][0]["usdinr"] == 84.1

        r_rates = await client.get("/api/v1/macro/rates?start=2025-01-01&end=2025-01-31")
        assert r_rates.status_code == 200
        rates_body = r_rates.json()
        assert rates_body["count"] == 1
        assert rates_body["latest"] == {
            "date": "2025-01-31",
            "india_10y_pct": 6.8,
            "india_short_rate_pct": 6.35,
            "rbi_repo_pct": 6.5,
            "india_cpi_index": 191.0,
            "source": "FRED",
        }

        r_fpi = await client.get("/api/v1/macro/fpi-monthly?start=2025-01-01&end=2025-01-31")
        assert r_fpi.status_code == 200
        fpi_body = r_fpi.json()
        assert fpi_body["count"] == 1
        assert fpi_body["records"][0]["EquityNet_Cr"] == 5400.25

        r_aum = await client.get("/api/v1/mutual-funds/aum?start=2025-01-01&end=2025-01-31&category=Equity")
        assert r_aum.status_code == 200
        aum_body = r_aum.json()
        assert aum_body["count"] == 1
        assert aum_body["records"][0]["Category"] == "Equity Oriented"
        assert aum_body["records"][0]["AUM_Cr"] == 3000000.0

        # Inverted date ranges must return 400
        for path in (
            "/api/v1/macro/fx?start=2025-02-01&end=2025-01-01",
            "/api/v1/macro/rates?start=2025-02-01&end=2025-01-01",
            "/api/v1/macro/fpi-monthly?start=2025-02-01&end=2025-01-01",
            "/api/v1/mutual-funds/aum?start=2025-02-01&end=2025-01-01",
        ):
            r_bad = await client.get(path)
            assert r_bad.status_code == 400
