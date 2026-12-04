"""Targeted regression tests for data, cache, provider, and AI context audit fixes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import numpy as np
import pandas as pd
import pytest

from app.models.database import AnalyticsCache, FetchLog, NSEBhavcopy, NSEInstitutionalFlow, PortfolioPosition
from app.services import ai_context_service as ai_ctx
from app.services import cache_service as cache_mod
from app.services import source_preference_service as pref_mod
from app.services.ai_context_india import compose_india_composite, liquidity_component_coverage
from app.services.ai_dossier_service import AIDossierService
from app.services.alpha_vantage_service import (
    AlphaVantageInvalidInputError,
    AlphaVantageService,
    AlphaVantageUnknownTickerError,
    KeyPool,
)
from app.services.cache_service import CacheService, ProviderUnavailableError, _note_runtime_config
from app.services.company_data_service import CompanyDataService, _YF_FUNDAMENTALS_MAX_ENTRIES
from app.services.data_service import DataService, session_db_lock
from app.services.india_data_service import IndiaDataService


# ---------------------------------------------------------------------------
# 1. CacheService
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cache_service_preserves_disabled_snapshot_on_db_read_error():
    prev_fp = cache_mod._RUNTIME_CONFIG_FINGERPRINT
    prev_snap = cache_mod._RUNTIME_CONFIG_SNAPSHOT
    try:
        _note_runtime_config("30:false")
        broken_db = MagicMock()
        broken_db.execute = AsyncMock(side_effect=RuntimeError("db locked"))
        svc = CacheService(broken_db, ttl_minutes=60)
        cfg = await svc.get_runtime_config()
        assert cfg.enabled is False
        assert cfg.ttl_minutes == 30
    finally:
        cache_mod._RUNTIME_CONFIG_FINGERPRINT = prev_fp
        cache_mod._RUNTIME_CONFIG_SNAPSHOT = prev_snap


@pytest.mark.asyncio
async def test_cache_stats_consolidated_counts_consistent(test_db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    test_db.add_all([
        AnalyticsCache(
            ticker="AAA.NS", metric_name="vol", metric_value=0.2,
            calculation_date=now, expires_at=now + timedelta(hours=1),
        ),
        AnalyticsCache(
            ticker="BBB.NS", metric_name="vol", metric_value=0.3,
            calculation_date=now, expires_at=now - timedelta(hours=1),
        ),
        FetchLog(ticker="AAA.NS", status="success", source_used="bfinance", timestamp=now),
        FetchLog(ticker="BBB.NS", status="failed", source_used="yfinance", timestamp=now),
    ])
    await test_db.commit()

    stats = await CacheService(test_db).get_cache_stats()
    assert stats["total_cache_entries"] == 2
    assert stats["active_entries"] == 1
    assert stats["expired_entries"] == 1
    assert stats["recent_fetch_attempts"] == 2
    assert stats["success_rate_24h"] == 50.0


# ---------------------------------------------------------------------------
# 2. SourcePreferenceService
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_set_primary_source_does_not_mutate_global_on_commit_failure():
    prev_order = list(pref_mod._ACTIVE_SOURCE_ORDER)
    try:
        pref_mod._ACTIVE_SOURCE_ORDER = ["bfinance", "yfinance"]
        db = MagicMock()
        read_res = MagicMock()
        read_res.scalar_one_or_none.return_value = "bfinance"
        db.execute = AsyncMock(side_effect=[read_res, None])
        db.commit = AsyncMock(side_effect=RuntimeError("disk full"))
        db.rollback = AsyncMock()

        with pytest.raises(RuntimeError, match="disk full"):
            await pref_mod.set_primary_source(db, "yfinance")

        assert pref_mod.get_active_source_order() == ["bfinance", "yfinance"]
        db.rollback.assert_awaited_once()
    finally:
        pref_mod._ACTIVE_SOURCE_ORDER = prev_order


# ---------------------------------------------------------------------------
# 3. AlphaVantageService
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_alpha_vantage_does_not_burn_all_keys_on_unknown_ticker():
    svc = AlphaVantageService()
    svc.pool = KeyPool(["key1", "key2", "key3"], daily_limit=25, minute_limit=5)
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"Error Message": "Invalid API call. Unknown symbol."}

    with patch("app.services.alpha_vantage_service.requests.get", return_value=mock_resp) as mock_get:
        with pytest.raises(AlphaVantageUnknownTickerError):
            await svc._make_request("GLOBAL_QUOTE", {"symbol": "NOPE"})
        assert mock_get.call_count == 1


@pytest.mark.asyncio
async def test_alpha_vantage_quote_rejects_inf_volume_and_sanitizes_nan_fields():
    svc = AlphaVantageService()
    with patch.object(
        svc,
        "_make_request",
        new=AsyncMock(return_value={
            "Global Quote": {
                "01. symbol": "AAPL",
                "05. price": "150.0",
                "06. volume": "inf",
            }
        }),
    ):
        with pytest.raises(AlphaVantageInvalidInputError):
            await svc.fetch_global_quote("AAPL")

    with patch.object(
        svc,
        "_make_request",
        new=AsyncMock(return_value={
            "Global Quote": {
                "01. symbol": "AAPL",
                "05. price": "150.0",
                "06. volume": "1000",
                "08. previous close": "nan",
                "10. change percent": "inf%",
            }
        }),
    ):
        quote = await svc.fetch_global_quote("AAPL")
        assert quote is not None
        assert quote["previous_close"] is None
        assert quote["change_percent"] is None


# ---------------------------------------------------------------------------
# 4. CompanyDataService
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_company_data_fundamentals_cache_is_bounded_lru():
    svc = CompanyDataService()
    for i in range(_YF_FUNDAMENTALS_MAX_ENTRIES + 20):
        ticker = f"SYM{i}"
        mock_ticker = MagicMock()
        mock_ticker.info = {"longName": f"Company {i}", "marketCap": 1000 + i}
        with patch("yfinance.Ticker", return_value=mock_ticker):
            res = await svc.get_fundamentals(ticker, source_order=["yfinance"])
            assert res["name"] == f"Company {i}"

    assert len(svc._yf_fundamentals_cache) == _YF_FUNDAMENTALS_MAX_ENTRIES
    assert "SYM0" not in svc._yf_fundamentals_cache
    assert f"SYM{_YF_FUNDAMENTALS_MAX_ENTRIES + 19}" in svc._yf_fundamentals_cache


@pytest.mark.asyncio
async def test_company_data_statements_handles_duplicate_labels_and_inf():
    svc = CompanyDataService()
    df = pd.DataFrame(
        [[100.0, np.inf], [200.0, np.nan]],
        index=["Revenue", "Revenue"],
        columns=[pd.Timestamp("2025-03-31"), pd.Timestamp("2024-03-31")],
    )
    mock_ticker = MagicMock()
    mock_ticker.quarterly_income_stmt = df
    with patch("yfinance.Ticker", return_value=mock_ticker):
        out = await svc.get_financial_statements("AAPL", statement="income", freq="quarterly", source_order=["yfinance"])
    assert "Revenue" in out["metrics"]
    assert out["metrics"]["Revenue"]["2024-03-31"] is None


@pytest.mark.asyncio
async def test_company_data_insider_transactions_handles_inf_and_errors():
    svc = CompanyDataService()
    df = pd.DataFrame([{"Shares": np.inf, "Insider": "Alice", "Count": 5}])
    mock_ticker = MagicMock()
    mock_ticker.insider_transactions = df
    with patch("yfinance.Ticker", return_value=mock_ticker):
        records = await svc.get_insider_transactions("AAPL")
    assert records == [{"Shares": None, "Insider": "Alice", "Count": 5}]

    with patch("yfinance.Ticker", side_effect=RuntimeError("boom")):
        with pytest.raises(ProviderUnavailableError):
            await svc.get_insider_transactions("AAPL")


# ---------------------------------------------------------------------------
# 5. DataService
# ---------------------------------------------------------------------------

def test_data_service_l1_and_quote_memo_eviction_cleans_companion_dicts():
    orig_l1 = DataService._in_memory_df_cache.copy()
    orig_l1_src = dict(DataService._l1_sources)
    orig_l1_pref = dict(DataService._l1_preferences)
    orig_q = DataService._quote_memo.copy()
    orig_q_src = dict(DataService._quote_sources)
    try:
        DataService._in_memory_df_cache.clear()
        DataService._l1_sources.clear()
        DataService._l1_preferences.clear()
        for i in range(DataService._L1_MAX_ENTRIES + 5):
            t = f"T{i}.NS"
            DataService._l1_sources[t] = "bfinance"
            DataService._l1_preferences[t] = "bfinance|yfinance"
            DataService._l1_store(t, (1.0, pd.DataFrame(), 0))
        assert len(DataService._in_memory_df_cache) == DataService._L1_MAX_ENTRIES
        assert "T0.NS" not in DataService._l1_sources
        assert "T0.NS" not in DataService._l1_preferences

        DataService._quote_memo.clear()
        DataService._quote_sources.clear()
        for i in range(DataService._QUOTE_MEMO_MAX_ENTRIES + 5):
            DataService._quote_memo_store(f"Q{i}.NS", (1.0, {"ticker": f"Q{i}.NS"}), "bfinance|yfinance")
        assert len(DataService._quote_memo) == DataService._QUOTE_MEMO_MAX_ENTRIES
        assert len(DataService._quote_sources) == DataService._QUOTE_MEMO_MAX_ENTRIES
        assert "Q0.NS" not in DataService._quote_sources
    finally:
        DataService._in_memory_df_cache.clear()
        DataService._in_memory_df_cache.update(orig_l1)
        DataService._l1_sources.clear()
        DataService._l1_sources.update(orig_l1_src)
        DataService._l1_preferences.clear()
        DataService._l1_preferences.update(orig_l1_pref)
        DataService._quote_memo.clear()
        DataService._quote_memo.update(orig_q)
        DataService._quote_sources.clear()
        DataService._quote_sources.update(orig_q_src)


def test_normalize_yfinance_data_does_not_mutate_caller_multiindex_frame():
    svc = DataService(None)
    idx = pd.date_range("2025-01-01", periods=3)
    cols = pd.MultiIndex.from_tuples([
        ("Open", "AAPL"), ("High", "AAPL"), ("Low", "AAPL"),
        ("Close", "AAPL"), ("Adj Close", "AAPL"), ("Volume", "AAPL"),
    ])
    raw = pd.DataFrame(
        [[10, 11, 9, 10.5, 10.5, 100]] * 3,
        index=idx,
        columns=cols,
    )
    raw.index.name = "Date"
    out = svc._normalize_yfinance_data(raw, "AAPL")
    assert not out.empty
    assert isinstance(raw.columns, pd.MultiIndex)


@pytest.mark.asyncio
async def test_store_timeseries_chunks_large_payloads(test_db):
    svc = DataService(test_db)
    dates = pd.bdate_range("2022-01-03", periods=620)
    df = pd.DataFrame({
        "date": dates,
        "open": 100.0,
        "high": 105.0,
        "low": 95.0,
        "close": 102.0,
        "adj_close": 102.0,
        "volume": 1000,
    })
    ok = await svc._store_timeseries_data("CHUNKTEST.NS", df, source_used="yfinance")
    assert ok is True
    cov = await svc.get_coverage("CHUNKTEST.NS")
    assert cov["trading_days"] == 620


@pytest.mark.asyncio
async def test_fetch_ohlcv_batch_deduplicates_canonical_tickers(test_db):
    svc = DataService(test_db)
    calls = []

    async def fake_fetch(ticker, start, end, force_refresh=False, source_order=None):
        calls.append(ticker)
        return pd.DataFrame({"date": [pd.Timestamp("2025-01-02")], "close": [100.0]})

    with patch.object(svc, "fetch_historical_data", side_effect=fake_fetch):
        res = await svc.fetch_ohlcv_batch(["RELIANCE", "RELIANCE.NS", "TCS"])
    assert calls == ["RELIANCE.NS", "TCS.NS"]
    assert set(res["data"].keys()) == {"RELIANCE.NS", "TCS.NS"}


# ---------------------------------------------------------------------------
# 6. IndiaDataService
# ---------------------------------------------------------------------------

def test_india_normalize_bhav_rejects_nan_and_negative_delivery():
    svc = IndiaDataService(None)
    base = {
        "symbol": "RELIANCE",
        "open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0,
        "prev_close": 100.0, "avg_price": 101.0,
        "ttl_trd_qnty": 1000, "turnover_lacs": 10.0, "no_of_trades": 50,
    }
    assert svc._normalize_bhav_record({**base, "deliv_per": float("nan")}, datetime(2025, 1, 2)) is None
    assert svc._normalize_bhav_record({**base, "deliv_per": -5.0}, datetime(2025, 1, 2)) is None
    assert svc._normalize_bhav_record({**base, "deliv_qty": -1}, datetime(2025, 1, 2)) is None
    assert svc._normalize_bhav_record({**base, "deliv_per": 45.5, "deliv_qty": 450}, datetime(2025, 1, 2)) is not None


@pytest.mark.asyncio
async def test_india_delivery_anomalies_batched_single_query_and_flows_limit(test_db):
    svc = IndiaDataService(test_db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for d in range(1, 7):
        day = datetime(now.year, now.month, now.day) - timedelta(days=d)
        test_db.add(NSEInstitutionalFlow(date=day, category="FII", buy_value_crores=100, sell_value_crores=80, net_value_crores=20))
        test_db.add(NSEInstitutionalFlow(date=day, category="DII", buy_value_crores=90, sell_value_crores=70, net_value_crores=20))
        for sym in ("AAA", "BBB"):
            test_db.add(NSEBhavcopy(
                symbol=sym, date=day, series="EQ",
                open=100, high=105, low=95, close=102, prev_close=100, avg_price=101,
                ttl_trd_qnty=1000, turnover_lacs=10.0, no_of_trades=50,
                deliv_qty=500, deliv_per=80.0 if d == 1 else 40.0 + d,
            ))
    await test_db.commit()

    flows = await svc.get_institutional_flows(lookback_days=3)
    assert len(flows) == 3

    exec_count = 0
    orig_execute = test_db.execute

    async def counting_execute(*args, **kwargs):
        nonlocal exec_count
        exec_count += 1
        return await orig_execute(*args, **kwargs)

    with patch.object(test_db, "execute", side_effect=counting_execute):
        res = await svc.get_delivery_anomalies(["AAA.NS", "BBB.NS"], lookback_days=10, return_metadata=True)
    assert exec_count == 1
    assert set(res["covered_symbols"]) == {"AAA", "BBB"}


@pytest.mark.asyncio
async def test_india_liquidity_limits_handles_none_converted_value():
    svc = IndiaDataService(None)
    pos = PortfolioPosition(ticker="AAA.NS", quantity=10, last_price=100, market_value=1000)
    dates = pd.bdate_range("2025-01-02", periods=10)
    frame = pd.DataFrame({"close": [100.0 + i for i in range(10)], "volume": [10000] * 10}, index=dates)
    res = await svc.calculate_portfolio_liquidity_limits(
        [pos], {"AAA.NS": frame}, converted_values={"AAA.NS": None}
    )
    assert res["portfolio_value"] == 1000.0


# ---------------------------------------------------------------------------
# 7. ai_context_india
# ---------------------------------------------------------------------------

def test_ai_context_india_extracts_liquidity_universe_from_positions_fallback():
    composite = compose_india_composite(
        tickers=["AAA.NS", "BBB.NS"],
        liquidity={
            "data_status": "available",
            "positions": [{"ticker": "AAA.NS"}, {"ticker": "BBB.NS"}],
        },
    )
    assert composite["component_inputs"]["liquidity_limits"]["symbol_universe"] == ["AAA.NS", "BBB.NS"]

    cov = liquidity_component_coverage(
        {"universe_coverage": {"requested_tickers": ["AAA.NS"], "covered_tickers": ["AAA.NS"], "coverage_ratio": float("nan")}},
        component_status="available",
    )
    assert cov["coverage_ratio"] == 1.0


# ---------------------------------------------------------------------------
# 8. AIDossierService
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ai_dossier_validates_inputs_and_redacts_errors():
    svc = AIDossierService()
    with pytest.raises(ValueError):
        await svc.get_ai_dossier("")
    with pytest.raises(ValueError):
        await svc.get_ai_dossier("RELIANCE.NS", format="xml")  # type: ignore[arg-type]

    with patch("app.services.ai_dossier_service._to_thread", side_effect=RuntimeError("failed apikey=SECRET123")):
        with pytest.raises(RuntimeError) as exc_info:
            await svc.get_ai_dossier("RELIANCE.NS")
        assert "SECRET123" not in str(exc_info.value)
        assert "<REDACTED>" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 9. PortfolioContextService
# ---------------------------------------------------------------------------

def test_ai_context_as_of_compares_mixed_timezones_chronologically():
    # 10:00+05:30 is 04:30Z (OLDER than 05:00Z, even though lexicographically "10:00" > "05:00")
    payload = {
        "components": {
            "a": {"data": {"as_of": "2026-09-25T10:00:00+05:30"}},
            "b": {"data": {"as_of": "2026-09-25T05:00:00+00:00"}},
        }
    }
    assert ai_ctx._as_of(payload) == "2026-09-25T10:00:00+05:30"


@pytest.mark.asyncio
async def test_ai_context_stress_testing_runs_scenarios_in_parallel():
    active = 0
    max_active = 0

    async def fake_stress(req, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return {
            "scenario": req.scenario,
            "portfolio_impact": -0.1,
            "latest_observation_date": "2026-09-25",
            "universe_coverage": {"available_tickers": ["AAA.NS"]},
        }

    svc = ai_ctx.PortfolioContextService(
        db=Mock(), data_service=Mock(), analytics_engine=Mock(),
        benchmark_service=Mock(), cache_service=Mock(),
    )
    ctx = ai_ctx._BuildContext(
        options=ai_ctx.ContextOptions(),
        base_currency="INR",
        portfolio={},
        tickers=["AAA.NS"],
        ticker_csv="AAA.NS",
        total_value=1000.0,
        active_tickers=["AAA.NS"],
    )
    with patch("app.api.analytics.run_stress_test", side_effect=fake_stress):
        collected = await svc._collect_stress_testing(ctx)

    assert max_active >= 2
    assert len(collected.data["scenarios"]) == 4


def test_session_db_lock_unwraps_locked_proxy():
    class _FakeSession:
        pass
    raw_db = _FakeSession()
    lock1 = session_db_lock(raw_db)
    proxy = ai_ctx._LockedAsyncSessionProxy(raw_db, lock1)
    assert session_db_lock(proxy) is lock1
