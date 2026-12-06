"""
Wave 1 Backend Quantitative & Mathematical Accuracy Regression Suite.

Covers all 9 disk-verified findings from `review_backend_math.md`:
- P0-1: IT Act Sec 2(42A) >12 calendar months LTCG boundary in analyze_tax_harvest
- P0-2: Sec 70(2) STCL-vs-LTCG set-off, date-keyed 23-Jul-2024 CG rates,
        Sec 48 (7th proviso) STT non-deductibility, FY-aware Sec 194 TDS threshold
- P0-3: Goal planner effective-vs-continuous drift, STCG/LTCG SIP tranche tax,
        and Student-t fat-tail innovations
- P1-4: India 6.5% default risk_free_rate across config and quant services
- P1-5: EGARCH omega rescaling after 100x return scaling
- P1-6: Wilder 14-bar SMA-seeded ATR/RSI and 380-day 200-SMA warmup
- P1-7: Statsmodels HAC Newey-West SEs in cointegration hedge-ratio regression
- P2-8: Exact convex ERC (Spinu 2013), HiGHS LP default for min_cvar,
        and L1 turnover constraint/penalty in min_vol / min_cvar
- P2-9: Nearest-PSD covariance pre-projection in correlated portfolio stress
"""

from __future__ import annotations

import inspect
from datetime import date, datetime
from pathlib import Path
from typing import AsyncGenerator

import numpy as np
import pandas as pd
import pytest
import pytest_asyncio
import statsmodels.api as sm
from bfinance.lake.client import LakeClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db.database import Base
from app.models.database import PortfolioPosition
from app.services import optimization_service as opt
from app.services.analytics_engine import compute_hac_sharpe_se
from app.services.backtest_service import BacktestService, run_walk_forward_backtest
from app.services.cointegration_service import analyze_pair_cointegration, kpss_bandwidth
from app.services.indicators_service import IndicatorsService, _compute_sync
from app.services.ledger_service import (
    _calendar_anniversary,
    analyze_tax_harvest,
    generate_indian_tax_report,
    record_transaction,
)
from app.services.monte_carlo_service import (
    simulate_correlated_portfolio_stress,
    simulate_real_post_tax_goal,
)
from app.services.tax_report_service import (
    compute_dividend_tds_summary,
    generate_itr2_schedule_cg,
)
from app.services.volatility_service import VolatilityService


@pytest_asyncio.fixture
async def ledger_db() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with session_factory() as session:
        yield session

    await engine.dispose()


# ---------------------------------------------------------------------------
# P0-1: IT Act Sec 2(42A) >12 Calendar Months Boundary in analyze_tax_harvest
# ---------------------------------------------------------------------------


def test_p01_calendar_anniversary_handles_leap_years():
    assert _calendar_anniversary(date(2023, 6, 1)) == date(2024, 6, 1)
    assert _calendar_anniversary(date(2024, 2, 29)) == date(2025, 2, 28)
    assert _calendar_anniversary(date(2024, 6, 15)) == date(2025, 6, 15)


@pytest.mark.asyncio
async def test_p01_tax_harvest_strict_12m_anniversary_and_leap_year_boundary(
    ledger_db: AsyncSession,
):
    # Profitable lot bought 2023-06-01 (spans 2024 leap year Feb 29):
    # On 2024-06-01 (366 days, exact anniversary): STILL STCG, days_to_ltcg == 1
    # On 2024-06-02 (367 days, strictly > anniversary): LTCG
    ledger_db.add(
        PortfolioPosition(
            ticker="TCS.NS",
            weight=0.5,
            quantity=100.0,
            buy_price=1000.0,
            last_price=1800.0,
            market_value=180000.0,
            region="IN",
        )
    )
    # Loss lot bought 2024-06-01, evaluated 2025-06-01 (365 days, exact anniversary -> STCL)
    ledger_db.add(
        PortfolioPosition(
            ticker="WIPRO.NS",
            weight=0.5,
            quantity=100.0,
            buy_price=500.0,
            last_price=400.0,
            market_value=40000.0,
            region="IN",
        )
    )
    await ledger_db.commit()

    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "BUY",
            "trade_date": "2023-06-01",
            "quantity": 100.0,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "WIPRO.NS",
            "txn_type": "BUY",
            "trade_date": "2024-06-01",
            "quantity": 100.0,
            "price": 500.0,
            "currency": "INR",
        },
    )

    # Evaluate on exact leap-year anniversary (2024-06-01 = 366 days held)
    rep_anniv = await analyze_tax_harvest(ledger_db, portfolio_id=1, as_of_date=date(2024, 6, 1))
    assert rep_anniv["ltcg_125k_harvest_plan"] == []
    assert len(rep_anniv["ltcg_cliff_alerts"]) == 1
    assert rep_anniv["ltcg_cliff_alerts"][0]["ticker"] == "TCS.NS"
    assert rep_anniv["ltcg_cliff_alerts"][0]["holding_days"] == 366
    assert rep_anniv["ltcg_cliff_alerts"][0]["days_to_ltcg"] == 1

    # Evaluate 1 day after anniversary (2024-06-02 = 367 days held) -> LTCG harvestable
    rep_ltcg = await analyze_tax_harvest(ledger_db, portfolio_id=1, as_of_date=date(2024, 6, 2))
    assert rep_ltcg["ltcg_cliff_alerts"] == []
    assert len(rep_ltcg["ltcg_125k_harvest_plan"]) == 1
    assert rep_ltcg["ltcg_125k_harvest_plan"][0]["ticker"] == "TCS.NS"

    # Evaluate WIPRO loss lot on exact 1-year anniversary (2025-06-01 = 365 days) -> STCL, not LTCL
    rep_loss_stcl = await analyze_tax_harvest(ledger_db, portfolio_id=1, as_of_date=date(2025, 6, 1))
    wipro_stcl = next(c for c in rep_loss_stcl["tax_loss_harvest_candidates"] if c["ticker"] == "WIPRO.NS")
    assert wipro_stcl["loss_class"] == "STCL"

    # Evaluate WIPRO loss lot 1 day later (2025-06-02 = 366 days) -> LTCL
    rep_loss_ltcl = await analyze_tax_harvest(ledger_db, portfolio_id=1, as_of_date=date(2025, 6, 2))
    wipro_ltcl = next(c for c in rep_loss_ltcl["tax_loss_harvest_candidates"] if c["ticker"] == "WIPRO.NS")
    assert wipro_ltcl["loss_class"] == "LTCL"


# ---------------------------------------------------------------------------
# P0-2: Sec 70(2) STCL Offset, Date-Keyed CG Rates, Sec 48 STT, Sec 194 TDS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p02_sec70_2_stcl_offsets_ltcg_before_exemption(
    ledger_db: AsyncSession, tmp_path: Path
):
    lake = LakeClient(lake_dir=tmp_path)
    # LTCG = +200,000; STCL = -100,000 -> after Sec 70(2) set-off, net LTCG = 100,000 <= 125,000 -> 0 tax
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "BUY", "trade_date": "2023-01-10", "quantity": 100, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "SELL", "trade_date": "2025-08-15", "quantity": 100, "price": 3000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "BUY", "trade_date": "2025-05-01", "quantity": 100, "price": 2000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "SELL", "trade_date": "2025-09-01", "quantity": 100, "price": 1000.0},
    )

    rep = await generate_indian_tax_report(ledger_db, "default", financial_year="FY2025-26", lake=lake)
    s = rep["summary"]
    assert s["stcg_net"] == pytest.approx(-100_000.0)
    assert s["ltcg_net"] == pytest.approx(200_000.0)
    assert s["stcl_setoff_against_ltcg_inr"] == pytest.approx(100_000.0)
    assert s["ltcg_exemption_used"] == pytest.approx(100_000.0)
    assert s["taxable_ltcg"] == pytest.approx(0.0)
    assert s["estimated_ltcg_tax"] == pytest.approx(0.0)
    assert s["estimated_total_tax"] == pytest.approx(0.0)

    itr2 = await generate_itr2_schedule_cg(ledger_db, portfolio_id=1, fy="2025-26", lake=lake)
    assert itr2["stcl_setoff_against_ltcg_inr"] == pytest.approx(100_000.0)
    assert itr2["taxable_ltcg_inr"] == pytest.approx(0.0)
    assert itr2["estimated_ltcg_tax_inr"] == pytest.approx(0.0)
    assert itr2["estimated_total_tax_inr"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_p02_date_keyed_pre_and_post_budget_2024_rates(
    ledger_db: AsyncSession, tmp_path: Path
):
    lake = LakeClient(lake_dir=tmp_path)
    # FY 2023-24 (pre 2024-07-23): 15% STCG, 10% LTCG, Rs 1,00,000 exemption
    await record_transaction(
        ledger_db,
        {"ticker": "HDFCBANK.NS", "txn_type": "BUY", "trade_date": "2022-01-10", "quantity": 100, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "HDFCBANK.NS", "txn_type": "SELL", "trade_date": "2024-02-15", "quantity": 100, "price": 2500.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "SBIN.NS", "txn_type": "BUY", "trade_date": "2023-10-01", "quantity": 100, "price": 500.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "SBIN.NS", "txn_type": "SELL", "trade_date": "2024-03-01", "quantity": 100, "price": 700.0},
    )

    rep_2324 = await generate_indian_tax_report(ledger_db, "default", financial_year="FY2023-24", lake=lake)
    s2324 = rep_2324["summary"]
    # LTCG = 150,000 -> exemption 100,000 -> taxable 50,000 @ 10% = 5,000
    # STCG = 20,000 @ 15% = 3,000
    assert rep_2324["by_financial_year"][0]["ltcg_exemption_limit"] == pytest.approx(100_000.0)
    assert s2324["taxable_ltcg"] == pytest.approx(50_000.0)
    assert s2324["estimated_ltcg_tax"] == pytest.approx(5_000.0)
    assert s2324["estimated_stcg_tax"] == pytest.approx(3_000.0)

    # Split-rate FY 2024-25: pre-Jul-23 STCG (15%) + post-Jul-23 STCG (20%)
    await record_transaction(
        ledger_db,
        {"ticker": "ICICIBANK.NS", "txn_type": "BUY", "trade_date": "2024-04-02", "quantity": 100, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "ICICIBANK.NS", "txn_type": "SELL", "trade_date": "2024-06-15", "quantity": 100, "price": 1100.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "LT.NS", "txn_type": "BUY", "trade_date": "2024-07-25", "quantity": 100, "price": 3000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "LT.NS", "txn_type": "SELL", "trade_date": "2024-10-15", "quantity": 100, "price": 3100.0},
    )
    rep_2425 = await generate_indian_tax_report(ledger_db, "default", financial_year="FY2024-25", lake=lake)
    # 10,000 * 15% + 10,000 * 20% = 1,500 + 2,000 = 3,500
    assert rep_2425["summary"]["estimated_stcg_tax"] == pytest.approx(3_500.0)


@pytest.mark.asyncio
async def test_p02_sec48_stt_non_deductible_while_preserving_economic_pnl(
    ledger_db: AsyncSession, tmp_path: Path
):
    lake = LakeClient(lake_dir=tmp_path)
    # Buy 100 @ 1000, fees=100, taxes(STT)=200
    # Sell 100 @ 1500, fees=150, taxes(STT)=300
    # Gross = 50,000
    # Economic net = 50,000 - (100+200+150+300) = 49,250
    # Statutory taxable gain (Sec 48 7th proviso: STT not deductible) = 50,000 - (100+150) = 49,750
    await record_transaction(
        ledger_db,
        {
            "ticker": "AXISBANK.NS",
            "txn_type": "BUY",
            "trade_date": "2025-04-10",
            "quantity": 100,
            "price": 1000.0,
            "fees": 100.0,
            "taxes": 200.0,
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "AXISBANK.NS",
            "txn_type": "SELL",
            "trade_date": "2025-08-10",
            "quantity": 100,
            "price": 1500.0,
            "fees": 150.0,
            "taxes": 300.0,
        },
    )
    rep = await generate_indian_tax_report(ledger_db, "default", financial_year="FY2025-26", lake=lake)
    disp = rep["disposals"][0]
    assert disp["realized_pnl_net"] == pytest.approx(49_250.0)
    assert disp["allocated_stt"] == pytest.approx(500.0)
    assert disp["deductible_fees"] == pytest.approx(250.0)
    assert disp["taxable_capital_gain"] == pytest.approx(49_750.0)
    assert rep["summary"]["taxable_stcg"] == pytest.approx(49_750.0)
    assert rep["summary"]["estimated_stcg_tax"] == pytest.approx(49_750.0 * 0.20)


@pytest.mark.asyncio
async def test_p02_sec194_dividend_threshold_fy_aware(ledger_db: AsyncSession):
    # FY 2024-25: Rs 6,500 exceeds Rs 5,000 threshold -> 10% TDS = Rs 650
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "DIVIDEND", "trade_date": "2024-08-01", "quantity": 1000, "price": 6.5},
    )
    # FY 2025-26: Rs 6,500 does NOT exceed Rs 10,000 threshold -> 0 TDS; Rs 12,000 exceeds -> Rs 1,200 TDS
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "DIVIDEND", "trade_date": "2025-08-01", "quantity": 1000, "price": 6.5},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "COALINDIA.NS", "txn_type": "DIVIDEND", "trade_date": "2025-09-01", "quantity": 1000, "price": 12.0},
    )

    tds_2425 = await compute_dividend_tds_summary(ledger_db, portfolio_id=1, fy="2024-25")
    assert tds_2425["threshold_inr"] == pytest.approx(5_000.0)
    assert tds_2425["total_estimated_tds_inr"] == pytest.approx(650.0)

    tds_2526 = await compute_dividend_tds_summary(ledger_db, portfolio_id=1, fy="2025-26")
    assert tds_2526["threshold_inr"] == pytest.approx(10_000.0)
    assert tds_2526["total_estimated_tds_inr"] == pytest.approx(1_200.0)
    by_sym = {c["symbol"]: c for c in tds_2526["companies"]}
    assert by_sym["ITC.NS"]["tds_applicable"] is False
    assert by_sym["COALINDIA.NS"]["tds_applicable"] is True


# ---------------------------------------------------------------------------
# P0-3: Goal Planner Effective Drift, STCG/LTCG SIP Tranches, Student-t
# ---------------------------------------------------------------------------


def test_p03_goal_planner_effective_annual_drift_and_validation(tmp_path: Path):
    lake = LakeClient(lake_dir=tmp_path)
    res = simulate_real_post_tax_goal(
        initial_corpus_inr=100_000.0,
        monthly_sip_inr=0.0,
        horizon_years=30,
        target_goal_today_inr=1_000_000.0,
        expected_annual_return_pct=12.0,
        annual_volatility_pct=0.0,
        inflation_pct=0.0,
        apply_indian_ltcg_tax=False,
        n_simulations=20,
        seed=42,
        lake=lake,
    )
    expected_effective = 100_000.0 * (1.12**30)
    assert res["nominal_post_tax_percentiles"]["p50"] == pytest.approx(expected_effective, rel=1e-6)

    with pytest.raises(ValueError, match="-100.0"):
        simulate_real_post_tax_goal(expected_annual_return_pct=-100.0, lake=lake)


def test_p03_goal_planner_stcg_vs_ltcg_sip_tranche_tax(tmp_path: Path):
    lake = LakeClient(lake_dir=tmp_path)
    # Year-1 lumpsum: held 12 months (<=12m) -> 20% STCG, NO Rs 1.25L exemption
    res_y1 = simulate_real_post_tax_goal(
        initial_corpus_inr=500_000.0,
        monthly_sip_inr=0.0,
        horizon_years=1,
        target_goal_today_inr=500_000.0,
        expected_annual_return_pct=10.0,
        annual_volatility_pct=0.0,
        inflation_pct=0.0,
        apply_indian_ltcg_tax=True,
        n_simulations=20,
        seed=1,
        lake=lake,
    )
    # Gain = 50,000 -> 20% STCG = 10,000
    assert res_y1["estimated_median_ltcg_tax_inr"] == pytest.approx(10_000.0, abs=0.05)

    # 2-year SIP: Year-1 12 installments are LTCG, Year-2 12 installments are STCG (20%)
    monthly_sip = 50_000.0
    r_m = 1.12 ** (1.0 / 12.0)
    res_sip = simulate_real_post_tax_goal(
        initial_corpus_inr=0.0,
        monthly_sip_inr=monthly_sip,
        horizon_years=2,
        target_goal_today_inr=1_000_000.0,
        expected_annual_return_pct=12.0,
        annual_volatility_pct=0.0,
        inflation_pct=0.0,
        apply_indian_ltcg_tax=True,
        ltcg_rate_pct=12.5,
        ltcg_annual_exemption_inr=125_000.0,
        n_simulations=20,
        seed=1,
        lake=lake,
    )
    # Analytical check:
    # Months 0..11 grow for 24..13 months (LTCG); months 12..23 grow for 12..1 months (STCG)
    ltcg_nom = sum(monthly_sip * (r_m ** (24 - m)) for m in range(12))
    stcg_nom = sum(monthly_sip * (r_m ** (24 - m)) for m in range(12, 24))
    ltcg_gain = ltcg_nom - 12 * monthly_sip
    stcg_gain = stcg_nom - 12 * monthly_sip
    expected_tax = max(0.0, stcg_gain) * 0.20 + max(0.0, ltcg_gain - 125_000.0) * 0.125
    assert res_sip["estimated_median_ltcg_tax_inr"] == pytest.approx(expected_tax, abs=0.5)


def test_p03_goal_planner_student_t_innovations(tmp_path: Path):
    lake = LakeClient(lake_dir=tmp_path)
    res_t = simulate_real_post_tax_goal(
        initial_corpus_inr=500_000.0,
        monthly_sip_inr=25_000.0,
        horizon_years=10,
        target_goal_today_inr=5_000_000.0,
        expected_annual_return_pct=12.0,
        annual_volatility_pct=18.0,
        inflation_pct=6.0,
        n_simulations=1500,
        seed=42,
        lake=lake,
        innovation_dist="student_t",
    )
    assert res_t["innovation_dist"] == "student_t"
    assert np.isfinite(res_t["real_post_tax_percentiles"]["p50"])
    assert res_t["real_post_tax_percentiles"]["p10"] < res_t["real_post_tax_percentiles"]["p90"]


# ---------------------------------------------------------------------------
# P1-4: India 6.5% Default Risk-Free Rate Alignment
# ---------------------------------------------------------------------------


def test_p14_india_risk_free_rate_defaults_aligned_to_065():
    assert Settings().risk_free_rate == pytest.approx(0.065)
    assert inspect.signature(run_walk_forward_backtest).parameters["risk_free_rate"].default == pytest.approx(0.065)
    assert inspect.signature(BacktestService.run_walk_forward_backtest).parameters["risk_free_rate"].default == pytest.approx(0.065)
    assert inspect.signature(opt.optimize).parameters["risk_free_rate"].default == pytest.approx(0.065)
    assert inspect.signature(opt._black_litterman).parameters["risk_free_rate"].default == pytest.approx(0.065)
    assert inspect.signature(opt._black_litterman_solved).parameters["risk_free_rate"].default == pytest.approx(0.065)
    assert inspect.signature(compute_hac_sharpe_se).parameters["risk_free_rate"].default == pytest.approx(0.065)

    # Explicit caller override still honored
    rng = np.random.default_rng(7)
    r = rng.normal(0.0008, 0.012, size=252)
    hac_default = compute_hac_sharpe_se(r)
    hac_override = compute_hac_sharpe_se(r, risk_free_rate=0.02)
    assert hac_override["sharpe_ratio"] > hac_default["sharpe_ratio"]


# ---------------------------------------------------------------------------
# P1-5: EGARCH Omega Rescaling After 100x Scaling
# ---------------------------------------------------------------------------


def test_p15_egarch_omega_rescaled_to_decimal_log_variance():
    rng = np.random.default_rng(2025)
    # Daily returns with ~1.5% daily std -> decimal log-variance ~ ln(0.015^2) ≈ -8.40
    rets = pd.Series(rng.normal(0.0, 0.015, size=600))
    res = VolatilityService.forecast_garch_volatility(rets, horizon=1, vol_model="egarch", dist="normal")
    omega = res["params"]["omega"]
    beta = res["params"]["beta"]
    assert abs(beta) < 1.0
    uncond_log_var = omega / (1.0 - beta)
    # In decimal units, unconditional log-variance is near -8.4 (definitely < -4.0),
    # whereas unscaled 100x units would be near +0.8.
    assert -12.0 < uncond_log_var < -4.0


# ---------------------------------------------------------------------------
# P1-6: Wilder 14-Bar SMA-Seeded ATR & RSI and 380-Day Warmup
# ---------------------------------------------------------------------------


def test_p16_indicators_wilder_atr_rsi_and_380d_warmup():
    svc = IndicatorsService(db_session=None)
    start_str, end_str = svc._resolve_dates(lookback_days=90, end_date="2026-06-15")
    start_dt = datetime.strptime(start_str, "%Y-%m-%d")
    end_dt = datetime.strptime(end_str, "%Y-%m-%d")
    assert (end_dt - start_dt).days == 90 + 380

    # Synthetic 30-bar OHLCV with deterministic prices
    rng = np.random.default_rng(11)
    n = 30
    closes = 100.0 + np.cumsum(rng.normal(0.2, 1.5, size=n))
    highs = closes + np.abs(rng.normal(1.0, 0.3, size=n))
    lows = closes - np.abs(rng.normal(1.0, 0.3, size=n))
    df = pd.DataFrame(
        {
            "Date": pd.date_range("2026-01-01", periods=n, freq="B"),
            "Open": closes,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": np.full(n, 10000.0),
        }
    )

    out = _compute_sync(df, ["atr", "rsi"])
    atr = out["atr"].to_numpy()
    rsi = out["rsi"].to_numpy()

    # ATR: bars 0..12 are NaN; bar 13 is 14-bar SMA of TR[0..13]; bar 14 is Wilder recursion
    assert np.all(np.isnan(atr[:13]))
    tr = np.empty(n)
    tr[0] = highs[0] - lows[0]
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
    expected_atr_13 = float(np.mean(tr[:14]))
    expected_atr_14 = (expected_atr_13 * 13.0 + tr[14]) / 14.0
    assert atr[13] == pytest.approx(expected_atr_13, rel=1e-9)
    assert atr[14] == pytest.approx(expected_atr_14, rel=1e-9)

    # RSI: bars 0..13 are NaN; bar 14 is Wilder SMA-seeded RSI from deltas[1..14]
    assert np.all(np.isnan(rsi[:14]))
    deltas = np.diff(closes)
    gains = np.maximum(deltas, 0.0)
    losses = np.maximum(-deltas, 0.0)
    ag14 = float(np.mean(gains[:14]))
    al14 = float(np.mean(losses[:14]))
    expected_rsi_14 = 100.0 - (100.0 / (1.0 + ag14 / al14))
    assert rsi[14] == pytest.approx(expected_rsi_14, rel=1e-9)

    # Monotonic up-series -> RSI == 100.0 after warmup
    up_df = df.copy()
    up_df["Close"] = np.linspace(100.0, 130.0, n)
    up_rsi = _compute_sync(up_df, ["rsi"])["rsi"].to_numpy()
    assert np.all(np.isnan(up_rsi[:14]))
    assert up_rsi[14] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# P1-7: Statsmodels HAC Newey-West SE in Cointegration Hedge-Ratio Regression
# ---------------------------------------------------------------------------


def test_p17_cointegration_uses_hac_newey_west_standard_errors():
    rng = np.random.default_rng(42)
    n = 250
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    # Random walk leg B + strongly autocorrelated AR(1) cointegrated spread (phi=0.92)
    p_b = 100.0 + np.cumsum(rng.normal(0.0, 1.0, size=n))
    eps = np.zeros(n)
    for t in range(1, n):
        eps[t] = 0.92 * eps[t - 1] + rng.normal(0.0, 0.4)
    p_a = 10.0 + 1.5 * p_b + eps

    res = analyze_pair_cointegration(
        "LEG_A.NS",
        "LEG_B.NS",
        pd.Series(p_a, index=dates),
        pd.Series(p_b, index=dates),
    )
    assert res is not None
    expected_lags = kpss_bandwidth(n)
    assert res.hedge_regression_std_error_basis == f"ols_hac_newey_west_bartlett_maxlags_{expected_lags}"

    # Verify exact match with statsmodels HAC OLS
    ols_hac = sm.OLS(p_a, sm.add_constant(p_b, has_constant="add")).fit(
        cov_type="HAC", cov_kwds={"maxlags": expected_lags}
    )
    assert res.hedge_ratio_beta_std_error == pytest.approx(float(ols_hac.bse[1]), rel=1e-5)
    assert res.intercept_alpha_std_error == pytest.approx(float(ols_hac.bse[0]), rel=1e-5)

    # Confirm HAC SE is strictly larger than naive i.i.d. polyfit SE under strong autocorrelation
    _, cov_iid = np.polyfit(p_b, p_a, 1, cov=True)
    iid_beta_se = float(np.sqrt(cov_iid[0, 0]))
    assert res.hedge_ratio_beta_std_error > iid_beta_se * 1.5


# ---------------------------------------------------------------------------
# P2-8: Exact Convex ERC, HiGHS LP Default, and L1 Turnover Constraints
# ---------------------------------------------------------------------------


def test_p28_erc_risk_parity_exact_equal_risk_contributions():
    rng = np.random.default_rng(99)
    # Heterogeneous volatilities & correlations
    vols = np.array([0.008, 0.015, 0.025, 0.035])
    corr = np.array(
        [
            [1.0, 0.3, 0.1, 0.2],
            [0.3, 1.0, 0.4, 0.2],
            [0.1, 0.4, 1.0, 0.5],
            [0.2, 0.2, 0.5, 1.0],
        ]
    )
    cov_daily = np.outer(vols, vols) * corr
    L = np.linalg.cholesky(cov_daily)
    rets = pd.DataFrame(rng.standard_normal((400, 4)) @ L.T, columns=["A", "B", "C", "D"])

    for strat in ("erc", "risk_parity"):
        res = opt.optimize(rets, strat, include_uncertainty=False)
        assert res["problem_status"] == "optimal"
        w = np.array([res["weights"][c] for c in rets.columns], dtype=float)
        assert np.all(w > 0.0)
        assert float(w.sum()) == pytest.approx(1.0, abs=1e-4)

        # Verify exact Equal Risk Contribution: RC_i = w_i * (Sigma w)_i / (w^T Sigma w) == 1/4
        cov_ann = rets.cov().to_numpy(dtype=float) * opt.TRADING_DAYS
        port_var = float(w @ cov_ann @ w)
        rc = (w * (cov_ann @ w)) / port_var
        assert np.allclose(rc, np.full(4, 0.25), atol=1e-4)


def test_p28_highs_default_and_turnover_constraints_in_min_vol_and_min_cvar():
    rng = np.random.default_rng(77)
    rets = pd.DataFrame(
        np.column_stack(
            [
                rng.normal(0.0005, 0.006, 250),
                rng.normal(0.0004, 0.015, 250),
                rng.normal(0.0006, 0.025, 250),
                rng.normal(0.0003, 0.030, 250),
            ]
        ),
        columns=["LOW", "MID", "HIGH", "WILD"],
    )
    w_curr = {"LOW": 0.10, "MID": 0.30, "HIGH": 0.30, "WILD": 0.30}
    w_curr_vec = np.array([w_curr[c] for c in rets.columns])

    # Default min_cvar uses HiGHS
    res_cvar_default = opt.optimize(rets, "min_cvar", include_uncertainty=False)
    assert res_cvar_default["solver"] == "cvxpy/highs"

    # max_turnover caps one-way turnover 0.5 * ||w - w_curr||_1 <= max_turnover
    for strat in ("min_vol", "min_cvar"):
        res_unconstrained = opt.optimize(
            rets, strat, current_weights=w_curr, include_uncertainty=False
        )
        w_unc = np.array([res_unconstrained["weights"][c] for c in rets.columns])
        to_unc = 0.5 * float(np.sum(np.abs(w_unc - w_curr_vec)))
        assert to_unc > 0.25

        res_capped = opt.optimize(
            rets, strat, current_weights=w_curr, max_turnover=0.15, include_uncertainty=False
        )
        w_cap = np.array([res_capped["weights"][c] for c in rets.columns])
        to_cap = 0.5 * float(np.sum(np.abs(w_cap - w_curr_vec)))
        assert to_cap <= 0.15 + 1e-4

        res_pen = opt.optimize(
            rets,
            strat,
            current_weights=w_curr,
            turnover_penalty_bps=500.0,
            include_uncertainty=False,
        )
        w_pen = np.array([res_pen["weights"][c] for c in rets.columns])
        to_pen = 0.5 * float(np.sum(np.abs(w_pen - w_curr_vec)))
        assert to_pen <= to_unc + 1e-4


# ---------------------------------------------------------------------------
# P2-9: PSD Pre-Projection in Correlated Portfolio Stress
# ---------------------------------------------------------------------------


def test_p29_correlated_stress_handles_indefinite_covariance_matrix():
    # Indefinite symmetric matrix (has a strongly negative eigenvalue ~ -0.05)
    indef_cov = [
        [0.04, 0.038, 0.038],
        [0.038, 0.04, -0.038],
        [0.038, -0.038, 0.04],
    ]
    eigvals = np.linalg.eigvalsh(np.array(indef_cov))
    assert float(np.min(eigvals)) < -0.01

    res = simulate_correlated_portfolio_stress(
        weights=[0.4, 0.3, 0.3],
        mean_returns=[0.10, 0.08, 0.12],
        cov_matrix=indef_cov,
        n_paths=1000,
        horizon_days=63,
        seed=42,
    )
    assert all(np.isfinite(v) for v in res.values())
    assert res["p5"] <= res["p25"] <= res["p50"] <= res["p75"] <= res["p95"]
