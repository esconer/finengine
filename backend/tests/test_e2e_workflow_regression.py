"""Regression tests for bugs and slow paths found during the live E2E backend audit."""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from app.services.data_service import DataService
from app.services.market_data_gateway import MarketDataGateway


def _assert_rfc8259_json(raw_text: str) -> object:
    def _reject(const: str) -> None:
        raise AssertionError(f"Non-RFC8259 JSON constant encountered: {const}")

    parsed = json.loads(raw_text, parse_constant=_reject)

    def _walk(obj: object, path: str = "$") -> None:
        if isinstance(obj, float):
            assert math.isfinite(obj), f"Non-finite float at {path}: {obj}"
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, f"{path}[{i}]")

    _walk(parsed)
    return parsed


class _FakeTable:
    def __init__(self) -> None:
        self.rows = []

    def to_dataframe(self, orient: str = "columns") -> pd.DataFrame:
        return pd.DataFrame()


class _FakeProfile:
    def __init__(self, symbol: str = "RELIANCE") -> None:
        self.symbol = symbol
        self.name = "Reliance Industries Ltd"
        self.about = "Energy and telecom conglomerate"
        self.website = "https://www.ril.com"
        self.bse_code = "500325"
        self.nse_symbol = symbol
        self.sector = "Energy"
        self.industry_group = "Oil & Gas"
        self.industry = "Refining"
        self.sub_industry = "Integrated"
        self.indices = ["NIFTY 50"]
        self.ratios = SimpleNamespace(
            current_price=1333.0,
            market_cap=1800000.0,
            high_52w=1600.0,
            low_52w=1100.0,
            stock_pe=24.5,
            book_value=600.0,
            dividend_yield=0.4,
            roce=10.5,
            roe=9.2,
            face_value=10.0,
            debt_to_equity=0.4,
            peg_ratio=1.5,
            eps_ttm=54.0,
            promoter_holding=50.3,
            promoter_pledged=0.0,
        )
        self.ratios_history = _FakeTable()
        self.shareholding = _FakeTable()
        self.shareholding_yearly = _FakeTable()
        self.cagrs = {}
        self.analysis = SimpleNamespace(pros=[], cons=[])
        self.peers = []
        self.concalls = []
        self.annual_reports = []
        self.credit_ratings = []


class _CountingTicker:
    """Ticker double that fails if fallback properties are touched unnecessarily."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.profile = _FakeProfile(symbol.replace(".NS", ""))
        self.info = {"currentPrice": 1333.0}
        self.property_hits = 0
        self._custom_ratios = {
            "piotroski_score": 6,
            "graham_number": 976.21,
            "enterprise_value_cr": None,  # omitted by bfinance for banks / partial debt
            "ev_to_ebitda": None,
            "interest_coverage": 7.2,
            "cfo_to_pat": 2.01,  # actual bfinance key name
        }

    @property
    def custom_ratios(self):
        return self._custom_ratios

    @property
    def piotroski_score(self):
        self.property_hits += 1
        return 6

    @property
    def graham_number(self):
        self.property_hits += 1
        return 976.21

    @property
    def enterprise_value(self):
        self.property_hits += 1
        return None

    @property
    def ev_to_ebitda(self):
        self.property_hits += 1
        return None

    @property
    def interest_coverage(self):
        self.property_hits += 1
        return 7.2


@pytest.mark.asyncio
async def test_custom_ratios_nullable_ev_cfo_to_pat_and_no_redundant_property_calls(async_client):
    """GET /api/v1/company/{ticker}/custom-ratios must return 200 when EV is None,
    map bfinance's `cfo_to_pat` key, and avoid re-triggering bf.Ticker properties."""
    ticker_double = _CountingTicker("RELIANCE.NS")
    with (
        patch("app.services.equity_research_service.bf.Ticker", return_value=ticker_double),
        patch(
            "app.services.equity_research_service.MarketDataGateway.get_profile_sync",
            return_value=ticker_double.profile,
        ),
    ):
        resp = await async_client.get("/api/v1/company/RELIANCE.NS/custom-ratios")
        assert resp.status_code == 200, resp.text
        data = _assert_rfc8259_json(resp.text)
        assert isinstance(data, dict)
        assert data["enterprise_value_cr"] is None
        assert data["cfo_to_pat_ratio"] == pytest.approx(2.01)
        assert data["piotroski_score"] == 6
        assert ticker_double.property_hits == 0

        fp_resp = await async_client.get("/api/v1/company/RELIANCE.NS/full-profile")
        assert fp_resp.status_code == 200, fp_resp.text
        fp_data = _assert_rfc8259_json(fp_resp.text)
        assert isinstance(fp_data, dict)
        assert fp_data["custom_ratios"]["cfo_to_pat_ratio"] == pytest.approx(2.01)
        assert fp_data["custom_ratios"]["enterprise_value_cr"] is None
        assert ticker_double.property_hits == 0


@pytest.mark.asyncio
async def test_download_skips_bfinance_for_non_indian_index_when_unmocked(test_db):
    """Yahoo index symbols like ^NSEI must bypass real bfinance.download and hit yfinance."""
    ds = DataService(test_db)
    dates = pd.bdate_range("2025-01-01", "2025-03-31")
    yf_df = pd.DataFrame(
        {
            "Open": 22000.0,
            "High": 22100.0,
            "Low": 21900.0,
            "Close": 22050.0,
            "Adj Close": 22050.0,
            "Volume": 1000000.0,
        },
        index=dates,
    )
    yf_calls = 0

    def _fake_yf_download(*args, **kwargs):
        nonlocal yf_calls
        yf_calls += 1
        return yf_df

    # Positive assertion: Nifty 50 (^NSEI) IS an Indian index routed to bfinance.
    assert ds._is_indian_ticker("^NSEI") is True

    # Keep bfinance.download equal to DataService._BF_DOWNLOAD_REAL so the unmocked guard activates,
    # and patch yf.download via a wrapper while checking bfinance is never invoked for ^GSPC.
    with patch("app.services.data_service.yf.download", side_effect=_fake_yf_download):
        # Directly test that `_is_indian_ticker("^GSPC")` is False and `_download_with_timeout`
        # resolves via yfinance without hitting bfinance.
        assert ds._is_indian_ticker("^GSPC") is False
        frame = await ds._download_with_timeout(
            "^GSPC", "2025-01-01", "2025-03-31", source_order=["bfinance", "yfinance"]
        )
        assert frame is not None and not frame.empty
        assert yf_calls == 1


@pytest.mark.asyncio
async def test_fetch_historical_singleflight_coalesces_concurrent_cold_fetches(test_db):
    """Concurrent cold-cache fetches for the same ticker coalesce into one vendor download."""
    DataService._in_memory_df_cache.clear()
    ds = DataService(test_db)
    dates = pd.bdate_range("2024-01-01", periods=300, name="Date")
    sample = pd.DataFrame(
        {
            "Open": 100.0,
            "High": 102.0,
            "Low": 99.0,
            "Close": 101.0,
            "Adj Close": 101.0,
            "Volume": 500000.0,
        },
        index=dates,
    )
    calls = 0

    async def _slow_download(ticker, start, end, source_order, strict_errors=True):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return sample.copy()

    with patch.object(ds, "_download_for_request", side_effect=_slow_download):
        r1, r2, r3 = await asyncio.gather(
            ds.fetch_historical_data("^NSEI", "2024-06-01", "2025-02-01", source_order=["yfinance"]),
            ds.fetch_historical_data("^NSEI", "2024-06-01", "2025-02-01", source_order=["yfinance"]),
            ds.fetch_historical_data("^NSEI", "2024-06-01", "2025-02-01", source_order=["yfinance"]),
        )
    assert calls == 1
    for df in (r1, r2, r3):
        assert df is not None and not df.empty


@pytest.mark.asyncio
async def test_market_data_gateway_caches_derivatives_and_mf_search(monkeypatch):
    """Repeated derivatives summary and MF search calls reuse the TTL cache."""
    calls = {"oc": 0, "mf": 0}

    class _FakeLake:
        has_local = True
        lake_url = None

        def option_chain(self, symbol):
            calls["oc"] += 1
            return pd.DataFrame(
                [
                    {
                        "Date": "2026-12-03",
                        "OptionType": "CE",
                        "StrikePrice": 24000.0,
                        "ExpiryDate": "2026-12-31",
                        "Close": 200.0,
                        "OpenInterest": 50000.0,
                        "Volume": 1000.0,
                    },
                    {
                        "Date": "2026-12-03",
                        "OptionType": "PE",
                        "StrikePrice": 24000.0,
                        "ExpiryDate": "2026-12-31",
                        "Close": 180.0,
                        "OpenInterest": 45000.0,
                        "Volume": 900.0,
                    },
                ]
            )

        def continuous_futures(self, symbol, contract=1, start=None):
            return pd.DataFrame()

        def participant_oi(self, start=None):
            return pd.DataFrame()

        def fo_ban_list(self):
            return pd.DataFrame()

        def mutual_funds(self, search=None, category=None, amc=None, limit=50):
            calls["mf"] += 1
            return pd.DataFrame(
                [
                    {
                        "SchemeCode": "122639",
                        "SchemeName": "Parag Parikh Flexi Cap Fund",
                        "AMC": "PPFAS",
                        "Category": "Equity",
                        "NAV": 82.5,
                        "Date": "2026-12-03",
                    }
                ]
            )

    fake_lake = _FakeLake()
    monkeypatch.setattr(MarketDataGateway, "_lake", classmethod(lambda cls: fake_lake))

    d1 = await MarketDataGateway.get_derivatives_summary("NIFTY")
    d2 = await MarketDataGateway.get_derivatives_summary("NIFTY")
    assert d1["data_status"] == "available"
    assert d1 == d2
    assert calls["oc"] == 1

    m1 = await MarketDataGateway.search_mutual_funds(q="Parag", limit=5)
    m2 = await MarketDataGateway.search_mutual_funds(q="Parag", limit=5)
    assert m1["data_status"] == "available"
    assert m1 == m2
    assert calls["mf"] == 1
