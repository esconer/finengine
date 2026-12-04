"""Stage 3B regression tests: live-data edge cases, empty portfolio, tricky Indian symbols,
FIFO ledger atomicity, mutual funds, derivatives, and fast-fail error semantics.
"""

from __future__ import annotations

import json
import math
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pandas as pd
import pytest

from app.services.cache_service import UnknownTickerError
from app.services.company_data_service import CompanyDataService
from app.services.data_service import DataService
from app.services.market_data_gateway import MarketDataGateway
from app.services.screener_service import ScreenerService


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


# ---------------------------------------------------------------------------
# 1. Empty portfolio (0 positions): ZERO 500s across portfolio, ledger,
#    analytics, and AI context endpoints.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_empty_portfolio_endpoints_zero_500_and_rfc8259_json(async_client):
    """Every portfolio, ledger, analytics, and AI context route handles 0 positions cleanly."""
    calls = [
        ("GET", "/api/v1/portfolio", {}),
        ("GET", "/api/v1/portfolio/export/csv", {}),
        ("POST", "/api/v1/portfolio/normalize", {}),
        ("POST", "/api/v1/portfolio/rebalance", {"json": {"new_weights": {"RELIANCE.NS": 1.0}}}),
        ("GET", "/api/v1/portfolio/RELIANCE.NS", {}),
        ("DELETE", "/api/v1/portfolio/RELIANCE.NS", {}),
        ("GET", "/api/v1/portfolio/transactions", {}),
        ("GET", "/api/v1/portfolio/tax-lots", {}),
        ("GET", "/api/v1/portfolio/realized-gains", {}),
        ("GET", "/api/v1/portfolio/xirr", {}),
        ("GET", "/api/v1/analytics/summary", {}),
        ("GET", "/api/v1/analytics/realized-risk", {}),
        ("GET", "/api/v1/analytics/forecast-risk", {}),
        ("GET", "/api/v1/analytics/performance-history", {}),
        ("GET", "/api/v1/analytics/risk-score", {}),
        ("GET", "/api/v1/analytics/risk-contribution", {}),
        ("GET", "/api/v1/analytics/concentration", {}),
        ("GET", "/api/v1/analytics/liquidity", {}),
        ("GET", "/api/v1/analytics/liquidity-limits", {}),
        ("GET", "/api/v1/analytics/correlation-stability", {}),
        ("GET", "/api/v1/analytics/coint", {}),
        ("GET", "/api/v1/analytics/factor-exposure", {}),
        ("GET", "/api/v1/analytics/tails", {}),
        ("GET", "/api/v1/analytics/tail-dependence", {}),
        ("GET", "/api/v1/analytics/tear-sheet", {}),
        ("GET", "/api/v1/analytics/vol-cone", {}),
        ("GET", "/api/v1/analytics/volatility-sizing", {}),
        ("GET", "/api/v1/analytics/delivery-anomalies", {}),
        ("POST", "/api/v1/analytics/stress-test", {"json": {"scenario": "2008_financial_crisis"}}),
        ("POST", "/api/v1/analytics/monte-carlo", {"json": {"target_value": 1000000, "horizon_years": 5}}),
        ("POST", "/api/v1/analytics/optimize/run", {"json": {}}),
        ("POST", "/api/v1/analytics/backtest", {"json": {}}),
        (
            "POST",
            "/api/v1/analytics/marginal-trade-impact",
            {"json": {"legs": [{"ticker": "RELIANCE.NS", "target_weight": 0.1}]}},
        ),
        ("GET", "/api/v1/ai/context", {}),
    ]
    for method, path, kw in calls:
        resp = await async_client.request(method, path, **kw)
        assert resp.status_code < 500, f"{method} {path} returned {resp.status_code}: {resp.text}"
        if "application/json" in resp.headers.get("content-type", ""):
            _assert_rfc8259_json(resp.text)


# ---------------------------------------------------------------------------
# 2. Mutual funds: DatetimeIndex >= 355 days regression (was 500 TypeError)
#    and TTL cache hit verification.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mutual_fund_detail_datetime_index_365d_no_500_and_cached(async_client, monkeypatch):
    """lake.mutual_fund() returning a DatetimeIndex >= 355 days must compute 1Y CAGR without 500."""
    MarketDataGateway._response_cache.clear()
    dates = pd.bdate_range(end="2026-12-03", periods=270)
    # 270 business days > 365 calendar days
    nav_values = [100.0 + (i * 0.05) for i in range(len(dates))]
    mf_df = pd.DataFrame(
        {"NAV": nav_values, "SchemeName": ["Parag Parikh Flexi Cap Fund"] * len(dates)},
        index=dates,
    )
    calls = {"count": 0}

    class _FakeLake:
        has_local = True
        lake_url = None

        def mutual_fund(self, scheme_code, start=None):
            calls["count"] += 1
            if str(scheme_code) == "122639":
                return mf_df
            return pd.DataFrame()

    fake_lake = _FakeLake()
    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: fake_lake))

    r1 = await async_client.get("/api/v1/mutual-funds/122639?days=365")
    assert r1.status_code == 200, r1.text
    d1 = _assert_rfc8259_json(r1.text)
    assert isinstance(d1, dict)
    assert d1["data_status"] == "available"
    assert d1["scheme_code"] == "122639"
    assert d1["scheme_name"] == "Parag Parikh Flexi Cap Fund"
    assert d1["return_1y_pct"] is not None
    assert d1["annualized_vol_pct"] is not None
    assert d1["max_drawdown_pct"] is not None
    assert calls["count"] == 1

    # Second call served from TTL cache
    r2 = await async_client.get("/api/v1/mutual-funds/122639?days=365")
    assert r2.status_code == 200
    assert calls["count"] == 1

    # Unknown scheme code degrades cleanly to unavailable (200)
    r3 = await async_client.get("/api/v1/mutual-funds/99999999?days=365")
    assert r3.status_code == 200
    d3 = _assert_rfc8259_json(r3.text)
    assert isinstance(d3, dict)
    assert d3["data_status"] == "unavailable"


# ---------------------------------------------------------------------------
# 3. Derivatives summary: invalid symbol with market-wide data -> partial
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_derivatives_summary_invalid_symbol_marks_partial_not_available(async_client, monkeypatch):
    """When option_chain & futures are empty but market-wide participant_oi/ban_list exist,
    data_status must be 'partial' rather than 'available'."""
    MarketDataGateway._response_cache.clear()
    calls = {"oc": 0}

    class _FakeLake:
        has_local = True
        lake_url = None

        def option_chain(self, symbol):
            calls["oc"] += 1
            return pd.DataFrame()

        def continuous_futures(self, symbol, contract=1, start=None):
            return pd.DataFrame()

        def participant_oi(self, start=None):
            return pd.DataFrame(
                [{"Date": "2026-12-03", "Client Type": "FII", "FutureIndexLong": 1000, "FutureIndexShort": 900}]
            )

        def fo_ban_list(self):
            return pd.DataFrame([{"Symbol": "AMBUJACEM"}])

    fake_lake = _FakeLake()
    monkeypatch.setattr(MarketDataGateway, "_lake", staticmethod(lambda: fake_lake))

    r1 = await async_client.get("/api/v1/derivatives/summary?symbol=INVALID_XYZ999")
    assert r1.status_code == 200, r1.text
    d1 = _assert_rfc8259_json(r1.text)
    assert isinstance(d1, dict)
    assert d1["data_status"] == "partial"
    assert d1["option_chain"] == []
    assert d1["futures"] == []
    assert d1["fo_ban_list"] == ["AMBUJACEM"]
    assert calls["oc"] == 1

    # Second call hits cache
    r2 = await async_client.get("/api/v1/derivatives/summary?symbol=INVALID_XYZ999")
    assert r2.status_code == 200
    assert calls["oc"] == 1


# ---------------------------------------------------------------------------
# 4. Special Indian symbols: URL-encoded M&M.NS portfolio add/get/delete
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_special_indian_symbols_portfolio_crud(async_client):
    """M&M.NS (URL-encoded M%26M.NS), ZOMATO.NS, 500325.BO, NIFTYBEES.NS work through CRUD;
    INVALID_XYZ999.NS is rejected at validation (422) without 500."""
    fake_quote = {"current_price": 1200.0, "sector": "Automobiles", "currency": "INR"}
    with (
        patch("app.services.data_service.DataService.fetch_quote", new=AsyncMock(return_value=fake_quote)),
        patch("app.services.data_service.DataService.validate_ticker", new=AsyncMock(return_value=True)),
    ):
        for sym in ("M&M.NS", "ZOMATO.NS", "500325.BO", "NIFTYBEES.NS"):
            enc = quote(sym, safe="")
            r_add = await async_client.post(
                "/api/v1/portfolio/add",
                json={"ticker": sym, "weight": 0.25, "quantity": 5, "buy_price": 1000.0},
            )
            assert r_add.status_code == 200, f"add {sym} failed: {r_add.text}"
            r_get = await async_client.get(f"/api/v1/portfolio/{enc}")
            assert r_get.status_code == 200, f"get {sym} failed: {r_get.text}"
            assert _assert_rfc8259_json(r_get.text)["ticker"] == sym
            r_del = await async_client.delete(f"/api/v1/portfolio/{enc}")
            assert r_del.status_code == 200, f"delete {sym} failed: {r_del.text}"

    # Invalid underscore ticker fails validation cleanly (422)
    r_bad = await async_client.post(
        "/api/v1/portfolio/add",
        json={"ticker": "INVALID_XYZ999.NS", "weight": 0.1, "quantity": 1, "buy_price": 100.0},
    )
    assert r_bad.status_code == 422


# ---------------------------------------------------------------------------
# 5. Full FIFO Ledger lifecycle: BUY, idempotent replay, SPLIT, BONUS,
#    DIVIDEND, multi-FY SELL, oversell 400 rollback, and XIRR.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_full_fifo_ledger_lifecycle_and_oversell_atomic_rollback(async_client):
    """End-to-end FIFO ledger lifecycle with multi-FY realized gains, idempotency, and oversell rollback."""
    # BUY 10 @ 1400 in FY2024-25
    buy_payload = {
        "ticker": "RELIANCE.NS",
        "txn_type": "BUY",
        "trade_date": "2024-06-15",
        "quantity": 10,
        "price": 1400.0,
        "fees": 20.0,
        "taxes": 10.0,
        "idempotency_key": "stage3b-buy-1",
    }
    r1 = await async_client.post("/api/v1/portfolio/transactions", json=buy_payload)
    assert r1.status_code == 201, r1.text

    # Idempotent replay -> 200, no duplicate
    r_rep = await async_client.post("/api/v1/portfolio/transactions", json=buy_payload)
    assert r_rep.status_code == 200, r_rep.text
    assert r_rep.json()["idempotent_replay"] is True

    # SPLIT 2:1 -> 20 shares
    r_split = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "SPLIT",
            "trade_date": "2024-09-01",
            "split_ratio": 2.0,
            "idempotency_key": "stage3b-split-1",
        },
    )
    assert r_split.status_code == 201, r_split.text

    # BONUS 1:1 (ratio 2.0) -> 40 shares
    r_bonus = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "BONUS",
            "trade_date": "2024-10-28",
            "split_ratio": 2.0,
            "quantity": 20,
            "idempotency_key": "stage3b-bonus-1",
        },
    )
    assert r_bonus.status_code == 201, r_bonus.text

    # DIVIDEND
    r_div = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "DIVIDEND",
            "trade_date": "2024-11-15",
            "quantity": 40,
            "price": 10.0,
            "idempotency_key": "stage3b-div-1",
        },
    )
    assert r_div.status_code == 201, r_div.text

    # Partial SELL 10 in FY2024-25 (STCG)
    r_s1 = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2025-02-10",
            "quantity": 10,
            "price": 1250.0,
            "fees": 15.0,
            "taxes": 5.0,
            "idempotency_key": "stage3b-sell-fy2425",
        },
    )
    assert r_s1.status_code == 201, r_s1.text

    # Partial SELL 10 in FY2025-26 (LTCG > 365 days)
    r_s2 = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2025-08-20",
            "quantity": 10,
            "price": 1350.0,
            "fees": 15.0,
            "taxes": 5.0,
            "idempotency_key": "stage3b-sell-fy2526",
        },
    )
    assert r_s2.status_code == 201, r_s2.text

    # Snapshot before oversell
    txns_before = (await async_client.get("/api/v1/portfolio/transactions")).json()
    lots_before = (await async_client.get("/api/v1/portfolio/tax-lots?include_closed=true")).json()

    # Oversell 999 shares -> 400 refusal with atomic rollback
    r_over = await async_client.post(
        "/api/v1/portfolio/transactions",
        json={
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2025-09-01",
            "quantity": 999,
            "price": 1360.0,
            "idempotency_key": "stage3b-oversell",
        },
    )
    assert r_over.status_code == 400, r_over.text
    assert "Oversell" in r_over.text

    txns_after = (await async_client.get("/api/v1/portfolio/transactions")).json()
    lots_after = (await async_client.get("/api/v1/portfolio/tax-lots?include_closed=true")).json()
    assert txns_after == txns_before
    assert lots_after == lots_before

    # Multi-FY realized gains
    rg_all = _assert_rfc8259_json((await async_client.get("/api/v1/portfolio/realized-gains")).text)
    rg_2425 = _assert_rfc8259_json((await async_client.get("/api/v1/portfolio/realized-gains?fy=FY2024-25")).text)
    rg_2526 = _assert_rfc8259_json((await async_client.get("/api/v1/portfolio/realized-gains?fy=FY2025-26")).text)
    assert len(rg_all["disposals"]) == 2
    assert len(rg_2425["disposals"]) == 1
    assert len(rg_2526["disposals"]) == 1

    # Live XIRR with explicit terminal market value
    r_xirr = await async_client.get("/api/v1/portfolio/xirr?current_market_value=28000")
    assert r_xirr.status_code == 200, r_xirr.text
    xirr_data = _assert_rfc8259_json(r_xirr.text)
    assert xirr_data["status"] == "ok"
    assert xirr_data["xirr"] is not None


# ---------------------------------------------------------------------------
# 6. Unknown ticker fast-fail regressions:
#    - fetch_quote KeyError('currentTradingPeriod') -> 404 (not 503)
#    - fetch_historical_data breaks on UnknownTickerError (1 attempt, not 3)
#    - get_financial_statements NotImplementedError -> 404 (not 503)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fetch_quote_fast_info_keyerror_returns_unknown_ticker_not_503(test_db):
    """yfinance FastInfo raising KeyError('currentTradingPeriod') on an unknown symbol
    must fall through to history() and raise UnknownTickerError (404), not ProviderUnavailableError (503)."""
    ds = DataService(test_db)

    class _BrokenFastInfo:
        def __getattr__(self, name: str):
            raise KeyError("currentTradingPeriod")

    class _FakeYFTicker:
        fast_info = _BrokenFastInfo()
        info = {}

        def history(self, period="2d"):
            return pd.DataFrame()

    with (
        patch("app.services.data_service.yf.Ticker", return_value=_FakeYFTicker()),
        patch.object(ds, "_fallback_quote", new=AsyncMock(return_value=None)),
    ):
        with pytest.raises(UnknownTickerError):
            await ds.fetch_quote("INVALID_XYZ999.NS")


@pytest.mark.asyncio
async def test_fetch_historical_does_not_retry_unknown_ticker(test_db):
    """UnknownTickerError is non-transient and must abort the retry loop after 1 attempt."""
    DataService._in_memory_df_cache.clear()
    ds = DataService(test_db)
    calls = {"n": 0}

    async def _always_unknown(*args, **kwargs):
        calls["n"] += 1
        raise UnknownTickerError("No vendor returned data", provider="market data")

    with (
        patch.object(ds, "_download_with_timeout", side_effect=_always_unknown),
        patch.object(ds, "_fetch_from_alpha_vantage", new=AsyncMock(return_value=None)),
    ):
        with pytest.raises(UnknownTickerError):
            await ds.fetch_historical_data(
                "INVALID_XYZ999.NS",
                "2026-11-01",
                "2026-12-01",
                source_order=["bfinance", "yfinance"],
            )
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_financial_statements_not_implemented_returns_unknown_ticker_404():
    """bfinance raising NotImplementedError for ETF/unknown quarterly statements + empty yfinance
    must raise UnknownTickerError (404), not ProviderUnavailableError (503)."""
    svc = CompanyDataService()

    class _FakeBFTicker:
        def get_income_stmt(self, freq="quarterly"):
            raise NotImplementedError("quarterly statements not supported")

    class _FakeYFTicker:
        quarterly_income_stmt = pd.DataFrame()

    with (
        patch("bfinance.Ticker", return_value=_FakeBFTicker()),
        patch("yfinance.Ticker", return_value=_FakeYFTicker()),
    ):
        with pytest.raises(UnknownTickerError):
            await svc.get_financial_statements(
                "NIFTYBEES.NS",
                statement="income",
                freq="quarterly",
                source_order=["bfinance", "yfinance"],
            )


# ---------------------------------------------------------------------------
# 7. ScreenerService.run_custom_screen L1 TTL cache verification
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_custom_screener_caches_identical_filter_requests(monkeypatch):
    """Repeated custom screen requests with identical filters reuse L1 TTL cache."""
    ScreenerService._cache.clear()
    calls = {"runs": 0}

    class _FakeScreen:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run(self, max_stocks=None):
            calls["runs"] += 1
            return pd.DataFrame(
                [
                    {
                        "Symbol": "M&M",
                        "Name": "Mahindra & Mahindra Ltd",
                        "Price": 3391.0,
                        "MarketCap_Cr": 420000.0,
                        "PE": 28.0,
                        "ROCE_%": 18.0,
                        "ROE_%": 16.0,
                        "DivYield_%": 0.7,
                    }
                ]
            )

    monkeypatch.setattr("app.services.screener_service.bf.Screen", _FakeScreen)
    svc = ScreenerService()
    r1 = await svc.run_custom_screen(min_roce=15.0, max_pe=30.0, max_stocks=10)
    r2 = await svc.run_custom_screen(min_roce=15.0, max_pe=30.0, max_stocks=10)
    assert r1["count"] == 1
    assert r2["count"] == 1
    assert r1["stocks"][0]["ticker"] == "M&M.NS"
    assert calls["runs"] == 1
