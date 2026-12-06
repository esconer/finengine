"""Swarm T-01 unit tests for data contracts, tz-date normalization, RF basis, benchmark dedup, and Amihud adj_close."""

from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from app.models.schemas import BulkAddPositionItem, BulkAddRequest, PortfolioPositionBase
from app.services.benchmark_service import _close_series
from app.services.data_service import DataService, _frame_dates
from app.services.india_data_service import IndiaDataService, compute_amihud_illiquidity
from app.services.market_data_gateway import MarketDataGateway


def test_bulk_add_request_accepts_portfolio_position_base_and_optional_weight():
    """BulkAddRequest accepts PortfolioPositionBase, BulkAddPositionItem, and dicts with optional weight."""
    base_pos = PortfolioPositionBase(ticker="AAPL", weight=0.25, quantity=2, buy_price=150.0)
    bulk_pos = BulkAddPositionItem(ticker="TCS.NS", quantity=5, buy_price=3500.0)
    req = BulkAddRequest(
        positions=[
            base_pos,
            bulk_pos,
            {"ticker": "INFY.NS", "quantity": 10, "buy_price": 1500.0},
        ],
        auto_normalize=True,
    )
    assert len(req.positions) == 3
    assert all(isinstance(p, BulkAddPositionItem) for p in req.positions)
    assert req.positions[0].ticker == "AAPL"
    assert req.positions[0].weight == pytest.approx(0.25)
    assert req.positions[1].weight is None
    assert req.positions[2].weight is None


@pytest.mark.parametrize("index_symbol", ["^NSEI", "^BSESN", "^NSEBANK"])
def test_normalize_quote_payload_accepts_indian_index_symbols(index_symbol: str):
    """Indian benchmark index quotes with INR currency must be recognized as Indian and not raise."""
    payload = {
        "ticker": index_symbol,
        "current_price": 24500.0,
        "currency": "INR",
        "source": "bfinance",
    }
    normalized = DataService._normalize_quote_payload(payload, index_symbol)
    assert normalized["ticker"] == index_symbol
    assert normalized["is_indian"] is True
    assert normalized["currency"] == "INR"


def test_data_service_ist_tz_dates_preserve_exchange_calendar_day():
    """IST midnight timestamps must not shift to previous UTC day or drop the first bar in _slice_window."""
    ist_dates = pd.date_range("2026-01-05", periods=5, freq="B", tz="Asia/Kolkata")
    raw_yf = pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "High": [101.0, 102.0, 103.0, 104.0, 105.0],
            "Low": [99.0, 100.0, 101.0, 102.0, 103.0],
            "Close": [100.5, 101.5, 102.5, 103.5, 104.5],
            "Adj Close": [100.5, 101.5, 102.5, 103.5, 104.5],
            "Volume": [1000, 1100, 1200, 1300, 1400],
        },
        index=pd.DatetimeIndex(ist_dates, name="Date"),
    )

    svc = DataService(None)  # type: ignore[arg-type]
    norm = svc._normalize_yfinance_data(raw_yf, "RELIANCE.NS")
    assert norm["date"].dt.tz is None
    assert norm["date"].iloc[0] == pd.Timestamp("2026-01-05")
    assert norm["date"].iloc[-1] == pd.Timestamp("2026-01-09")

    # Also verify _frame_dates, _frame_bounds, and _slice_window directly on tz-aware frames
    tz_col_df = pd.DataFrame({"date": ist_dates, "close": [100.0, 101.0, 102.0, 103.0, 104.0]})
    dates = _frame_dates(tz_col_df)
    assert dates.iloc[0] == pd.Timestamp("2026-01-05")
    assert dates.iloc[-1] == pd.Timestamp("2026-01-09")

    bounds = DataService._frame_bounds(tz_col_df)
    assert bounds == (pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-09"))

    sliced = DataService._slice_window(tz_col_df, "2026-01-05", "2026-01-09")
    assert len(sliced) == 5

    # Mixed DST offsets in object Series must also preserve local wall-clock dates
    mixed_df = pd.DataFrame(
        {
            "date": ["2026-10-30 00:00:00-04:00", "2026-11-02 00:00:00-05:00"],
            "close": [10.0, 11.0],
        }
    )
    mixed_dates = _frame_dates(mixed_df)
    assert list(mixed_dates) == [pd.Timestamp("2026-10-30"), pd.Timestamp("2026-11-02")]


@pytest.mark.asyncio
@pytest.mark.parametrize("basis_value", ["macro_rates", "per_session", "252_trading_days"])
@pytest.mark.parametrize(
    "dates",
    [
        ["2026-01-06", "2026-01-07"],  # Tue -> Wed (1 calendar day)
        ["2026-01-02", "2026-01-05"],  # Fri -> Mon (3 calendar days)
    ],
)
async def test_risk_free_rate_per_session_252_basis(basis_value: str, dates: list[str]):
    """Per-session 252-day RF basis must annualize via (1 + rf)**252 - 1 regardless of weekday gap."""
    true_rf = 0.065
    r_session = (1.0 + true_rf) ** (1.0 / 252.0) - 1.0
    factors = pd.DataFrame({"RF": [r_session, r_session]}, index=pd.to_datetime(dates))
    factors.attrs["bfinance_factor_basis"] = {"RF": basis_value}

    class _FakeLake:
        has_local = True

        def factor_returns(self):
            return factors

    with patch.object(MarketDataGateway, "_lake", return_value=_FakeLake()):
        ann = await MarketDataGateway.get_latest_risk_free_rate()
    assert ann == pytest.approx(true_rf, abs=1e-5)


@pytest.mark.asyncio
async def test_mutual_fund_detail_deduplicates_nav_dates_before_vol():
    """Duplicate NAV dates must be deduplicated (keep='last') so zero returns do not bias vol downward."""
    MarketDataGateway.clear_cache()
    base_dates = pd.bdate_range("2025-01-02", periods=30)
    rng = np.random.default_rng(42)
    daily_rets = rng.normal(0.0005, 0.015, size=len(base_dates) - 1)
    navs = np.concatenate([[100.0], 100.0 * np.cumprod(1.0 + daily_rets)])

    clean_df = pd.DataFrame({"Date": base_dates, "NAV": navs, "SchemeName": "Test Fund"})
    # Inject 20 duplicate date rows (same date, stale NAV before final correction)
    dup_rows = pd.DataFrame(
        {"Date": base_dates[:20], "NAV": navs[:20] * 0.999, "SchemeName": "Test Fund"}
    )
    dirty_df = pd.concat([dup_rows, clean_df], ignore_index=True)

    class _FakeLake:
        has_local = True
        lake_url = None

        def __init__(self, frame: pd.DataFrame):
            self._frame = frame

        def mutual_fund(self, scheme_code, *, start=None):
            return self._frame

    with patch.object(MarketDataGateway, "_lake", return_value=_FakeLake(clean_df)):
        clean_res = await MarketDataGateway.get_mutual_fund_detail("120503", days=60)
    MarketDataGateway.clear_cache()
    with patch.object(MarketDataGateway, "_lake", return_value=_FakeLake(dirty_df)):
        dirty_res = await MarketDataGateway.get_mutual_fund_detail("120503", days=60)

    assert len(dirty_res["history"]) == len(clean_res["history"]) == 30
    assert dirty_res["annualized_vol_pct"] == clean_res["annualized_vol_pct"]


def test_benchmark_close_series_strips_tz_sorts_and_deduplicates():
    """_close_series must strip tz in wall-clock time, sort chronologically, and dedup keep='last'."""
    ist_dates = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-01-07 00:00:00+05:30"),
            pd.Timestamp("2026-01-05 00:00:00+05:30"),
            pd.Timestamp("2026-01-06 00:00:00+05:30"),
            pd.Timestamp("2026-01-06 00:00:00+05:30"),
        ]
    )
    # 1) Column branch
    col_df = pd.DataFrame({"date": ist_dates, "close": [24300.0, 24100.0, 24190.0, 24200.0]})
    s_col = _close_series(col_df)
    assert s_col is not None
    assert s_col.index.tz is None
    assert list(s_col.index) == [
        pd.Timestamp("2026-01-05"),
        pd.Timestamp("2026-01-06"),
        pd.Timestamp("2026-01-07"),
    ]
    assert list(s_col.values) == [24100.0, 24200.0, 24300.0]

    # 2) DatetimeIndex branch
    idx_df = pd.DataFrame({"close": [24300.0, 24100.0, 24190.0, 24200.0]}, index=ist_dates)
    s_idx = _close_series(idx_df)
    assert s_idx is not None
    assert s_idx.index.tz is None
    assert list(s_idx.index) == [
        pd.Timestamp("2026-01-05"),
        pd.Timestamp("2026-01-06"),
        pd.Timestamp("2026-01-07"),
    ]
    assert list(s_idx.values) == [24100.0, 24200.0, 24300.0]


@pytest.mark.asyncio
async def test_amihud_prefers_adj_close_on_stock_split():
    """Amihud illiquidity must use adj_close when present so stock splits do not inflate illiquidity."""
    dates = pd.bdate_range("2026-01-02", periods=10)
    # 5-for-1 stock split on day 5: unadjusted close drops 1000 -> 200 (-80%), adj_close stays ~200
    unadj_close = [1000.0, 1005.0, 1010.0, 1005.0, 1000.0, 200.0, 201.0, 202.0, 201.0, 200.0]
    adj_close = [200.0, 201.0, 202.0, 201.0, 200.0, 200.0, 201.0, 202.0, 201.0, 200.0]
    volume = [10_000, 10_000, 10_000, 10_000, 10_000, 50_000, 50_000, 50_000, 50_000, 50_000]

    frame = pd.DataFrame(
        {"date": dates, "close": unadj_close, "adj_close": adj_close, "volume": volume}
    )
    pos = SimpleNamespace(
        ticker="SPLIT.NS",
        market_value=500_000.0,
        quantity=2500.0,
        last_price=200.0,
        region="IN",
    )

    svc = IndiaDataService(None)  # type: ignore[arg-type]
    result = await svc.calculate_portfolio_liquidity_limits([pos], {"SPLIT.NS": frame})
    measured_amihud = result["positions"][0]["amihud_illiquidity"]

    rupee_vol = pd.Series(unadj_close) * pd.Series(volume)
    expected_amihud = round(
        compute_amihud_illiquidity(pd.Series(adj_close).pct_change().dropna(), rupee_vol), 6
    )
    inflated_amihud = round(
        compute_amihud_illiquidity(pd.Series(unadj_close).pct_change().dropna(), rupee_vol), 6
    )
    assert measured_amihud == pytest.approx(expected_amihud, abs=1e-6)
    assert measured_amihud < inflated_amihud / 5.0

    # Fallback to close when adj_close is absent
    frame_no_adj = frame.drop(columns=["adj_close"])
    fallback_res = await svc.calculate_portfolio_liquidity_limits([pos], {"SPLIT.NS": frame_no_adj})
    assert fallback_res["positions"][0]["amihud_illiquidity"] == pytest.approx(inflated_amihud, abs=1e-6)
