"""Unit and API tests for Portfolio Decision & Action Center."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Dict, Optional

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.analytics import get_data_service
from app.db.database import Base, get_db_session
from app.models.database import PortfolioPosition
from app.models.ledger import TaxLot
from app.services.decision_engine_service import (
    FO_BAN_STATUS_UNAVAILABLE,
    MODEL_DISCLOSURE,
    allocate_fresh_cash_inflow,
    apply_risk_budget_scaling,
    build_timing_signal,
    classify_action_ticket,
    compute_euler_vol_contributions,
    compute_four_cap_sizing,
    compute_portfolio_fit_score,
    compute_risk_parity_weights,
    ltcg_eligibility_days,
    project_box_simplex,
    quote_indian_leg_cost,
    simulate_fifo_sell_lots,
)
import main as main_module


# ---------------------------------------------------------------------------
# Deterministic Mock DataService
# ---------------------------------------------------------------------------


def _make_ohlcv_df(
    base_price: float,
    seed: int,
    days: int = 260,
    drift: float = 0.0005,
    vol: float = 0.015,
    daily_volume: int = 500_000,
    end_date: Optional[date] = None,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    end_d = end_date or date.today()
    idx = pd.bdate_range(end=end_d, periods=days)
    rets = rng.normal(loc=drift, scale=vol, size=days)
    prices = base_price * np.cumprod(1.0 + rets)
    # Rescale so final close equals base_price deterministically
    prices = prices * (base_price / prices[-1])
    highs = prices * 1.01
    lows = prices * 0.99
    volumes = np.full(days, daily_volume, dtype=float)
    return pd.DataFrame(
        {
            "open": prices,
            "high": highs,
            "low": lows,
            "close": prices,
            "volume": volumes,
        },
        index=idx,
    )


class _StubDataService:
    def __init__(
        self,
        frames: Dict[str, Optional[pd.DataFrame]],
        quotes: Optional[Dict[str, Optional[Dict[str, float]]]] = None,
    ):
        self.frames = frames
        self.quotes = quotes or {}

    async def fetch_historical_data(
        self,
        ticker: str,
        start: str,
        end: str,
        force_refresh: bool = False,
        source_order=None,
    ) -> Optional[pd.DataFrame]:
        return self.frames.get(ticker)

    async def fetch_quote(self, ticker: str) -> Optional[Dict[str, float]]:
        return self.quotes.get(ticker)


# ---------------------------------------------------------------------------
# Pure-Math Unit Tests
# ---------------------------------------------------------------------------


def test_project_box_simplex_enforces_cap_and_sum_one():
    raw = np.array([0.60, 0.25, 0.10, 0.03, 0.02])
    proj, u_eff, warn = project_box_simplex(raw, max_single_weight=0.25)
    assert warn is None
    assert u_eff == pytest.approx(0.25)
    assert np.all(proj >= -1e-12)
    assert np.all(proj <= 0.25 + 1e-9)
    assert float(np.sum(proj)) == pytest.approx(1.0, abs=1e-9)


def test_project_box_simplex_relaxes_infeasible_cap():
    raw = np.array([0.7, 0.2, 0.1])
    proj, u_eff, warn = project_box_simplex(raw, max_single_weight=0.20)
    assert warn is not None
    assert "relaxed" in warn.lower()
    assert u_eff == pytest.approx(1.0 / 3.0)
    assert np.allclose(proj, np.full(3, 1.0 / 3.0))


def test_risk_parity_and_euler_contributions():
    # Diagonal covariance with distinct vols: ERC weights should be proportional to 1/vol
    vols = np.array([0.10, 0.20, 0.40])
    cov = np.diag(vols ** 2)
    w_rp = compute_risk_parity_weights(cov)
    assert float(np.sum(w_rp)) == pytest.approx(1.0, abs=1e-8)
    assert np.all(w_rp > 0.0)

    sigma_p, rc_pct = compute_euler_vol_contributions(cov, w_rp)
    assert sigma_p is not None and sigma_p > 0.0
    assert float(np.sum(rc_pct)) == pytest.approx(100.0, abs=1e-6)
    assert np.allclose(rc_pct, np.full(3, 100.0 / 3.0), atol=1e-3)


def test_apply_risk_budget_scaling():
    cov = np.diag([0.30 ** 2, 0.30 ** 2])
    w = np.array([0.5, 0.5])
    # Portfolio vol = 0.30 / sqrt(2) ~= 21.21%
    scaled, cash_pct = apply_risk_budget_scaling(w, cov, risk_budget_pct=15.0)
    assert cash_pct > 0.0
    assert float(np.sum(scaled)) == pytest.approx(1.0 - cash_pct / 100.0, abs=1e-3)
    sigma_scaled = float(np.sqrt(scaled @ cov @ scaled))
    assert sigma_scaled == pytest.approx(0.15, abs=1e-3)

    # No scaling when budget is above current vol
    unscaled, cash_zero = apply_risk_budget_scaling(w, cov, risk_budget_pct=30.0)
    assert cash_zero == 0.0
    assert np.allclose(unscaled, w)


def test_ltcg_eligibility_days_sec_2_42a():
    # Exact 12-month anniversary is STILL STCG (1 day to LTCG)
    is_ltcg, days = ltcg_eligibility_days(date(2025, 1, 15), date(2026, 1, 15))
    assert is_ltcg is False
    assert days == 1

    # Strictly > 12 calendar months -> LTCG
    is_ltcg2, days2 = ltcg_eligibility_days(date(2025, 1, 15), date(2026, 1, 16))
    assert is_ltcg2 is True
    assert days2 == 0

    # Leap-year acquisition Feb 29, 2024 -> anniversary Feb 28, 2025 -> LTCG on Mar 1, 2025
    is_ltcg_leap_anniv, days_leap = ltcg_eligibility_days(date(2024, 2, 29), date(2025, 2, 28))
    assert is_ltcg_leap_anniv is False
    assert days_leap == 1
    is_ltcg_leap_ok, days_leap_ok = ltcg_eligibility_days(date(2024, 2, 29), date(2025, 3, 1))
    assert is_ltcg_leap_ok is True
    assert days_leap_ok == 0


def test_allocate_fresh_cash_inflow_tax_free_and_floor_invariant():
    plan = allocate_fresh_cash_inflow(
        tickers=["A.NS", "B.NS", "C.NS", "UNPRICED.NS"],
        current_values=[500_000.0, 200_000.0, 100_000.0, 0.0],
        target_weights=[0.25, 0.35, 0.35, 0.05],
        prices=[1000.0, 1500.0, 500.0, None],
        fresh_cash_inr=100_000.0,
        max_single_weight=0.35,
        trade_date=date(2025, 1, 15),
    )
    assert plan["deployed_inr"] <= 100_000.0
    assert plan["unallocated_residual_inr"] == pytest.approx(
        100_000.0 - plan["deployed_inr"], abs=0.01
    )
    assert plan["capital_gains_tax_inr"] == 0.0
    assert plan["estimated_statutory_cost_inr"] > 0.0
    alloc_tickers = {a["ticker"] for a in plan["allocations"]}
    assert "UNPRICED.NS" not in alloc_tickers
    assert "A.NS" not in alloc_tickers  # Already overweight
    for item in plan["allocations"]:
        assert isinstance(item["recommended_shares"], int)
        assert item["recommended_shares"] >= 1


def test_simulate_fifo_sell_lots_cliff_and_tax():
    as_of = date(2026, 12, 5)
    # Lot 1: acquired 355 days ago -> 11 days from LTCG (cliff!)
    # Lot 2: acquired 500 days ago -> already LTCG
    # Note: FIFO orders by acquired_date asc; pass oldest first here to test cliff lot explicitly
    cliff_acq = date(2025, 12, 15)  # anniversary 2026-12-15 -> first LTCG 2026-12-16 -> 11 days
    lots = [
        {
            "id": 10,
            "acquired_date": cliff_acq,
            "remaining_quantity": 100.0,
            "unit_cost": 1000.0,
        }
    ]
    sim = simulate_fifo_sell_lots(
        sell_qty=50.0,
        price_inr=2000.0,
        open_lots=lots,
        as_of_date=as_of,
    )
    # Gain = 50 * (2000 - 1000) = 50,000 -> STCG tax = 10,000; waiting saves 50,000 * 0.075 = 3,750
    assert sim["stcg_gain_inr"] == pytest.approx(50_000.0)
    assert sim["estimated_stcg_tax_inr"] == pytest.approx(10_000.0)
    assert sim["min_days_to_ltcg"] == 11
    assert sim["tax_saved_by_waiting_inr"] == pytest.approx(3_750.0)


def test_compute_four_cap_sizing_and_kelly_gate():
    # Case 1: All 4 caps active
    res = compute_four_cap_sizing(
        price_inr=1000.0,
        portfolio_value_inr=1_000_000.0,
        current_ticker_weight=0.05,
        current_sector_weight=0.15,
        max_single_weight=0.20,
        max_sector_weight=0.40,
        effective_positions=6.0,
        portfolio_vol=0.18,
        asset_vol=0.25,
        asset_mu=0.18,
        obs_count=120,
        adv_20d_inr=50_000_000.0,
    )
    assert res["caps"]["half_kelly_cap"]["amount_inr"] is not None
    assert res["caps"]["inverse_vol_cap"]["amount_inr"] is not None
    assert res["caps"]["concentration_sector_cap"]["amount_inr"] == pytest.approx(150_000.0)
    assert res["caps"]["adv_liquidity_cap"]["amount_inr"] == pytest.approx(5_000_000.0)
    assert res["optimal_amount_inr"] == min(
        c["amount_inr"] for c in res["caps"].values() if c["amount_inr"] is not None
    )
    assert res["optimal_shares"] == int(res["optimal_amount_inr"] // 1000.0)

    # Case 2: Short history (<60 obs) -> Half-Kelly is null with explicit reason
    res_short = compute_four_cap_sizing(
        price_inr=1000.0,
        portfolio_value_inr=1_000_000.0,
        current_ticker_weight=0.0,
        current_sector_weight=0.0,
        max_single_weight=0.20,
        max_sector_weight=0.40,
        effective_positions=5.0,
        portfolio_vol=0.18,
        asset_vol=0.20,
        asset_mu=0.25,
        obs_count=40,
        adv_20d_inr=10_000_000.0,
    )
    assert res_short["caps"]["half_kelly_cap"]["amount_inr"] is None
    assert res_short["caps"]["half_kelly_cap"]["unavailable_reason"] is not None


def test_timing_signal_priority_order():
    # 1. LTCG cliff beats ADV, Crisis, RSI
    s1 = build_timing_signal(
        action="TRIM",
        delta_inr=-500_000.0,
        adv_20d_inr=1_000_000.0,
        regime_state="crisis",
        include_technicals=True,
        rsi_14=20.0,
        ltcg_cliff_days=12,
        tax_saved_by_waiting_inr=4200.0,
    )
    assert "Wait 12 days" in s1

    # 2. ADV cap beats Crisis & RSI
    s2 = build_timing_signal(
        action="BUY",
        delta_inr=500_000.0,
        adv_20d_inr=1_000_000.0,
        regime_state="crisis",
        include_technicals=True,
        rsi_14=80.0,
    )
    assert "5 trading days" in s2

    # 3. Crisis beats RSI
    s3 = build_timing_signal(
        action="BUY",
        delta_inr=50_000.0,
        adv_20d_inr=50_000_000.0,
        regime_state="crisis",
        include_technicals=True,
        rsi_14=80.0,
    )
    assert "Crisis Regime" in s3

    # 4. RSI overbought on BUY
    s4 = build_timing_signal(
        action="ADD",
        delta_inr=50_000.0,
        adv_20d_inr=50_000_000.0,
        regime_state="calm",
        include_technicals=True,
        rsi_14=76.5,
    )
    assert "overbought" in s4

    # 5. Default
    s5 = build_timing_signal(
        action="ADD",
        delta_inr=50_000.0,
        adv_20d_inr=50_000_000.0,
        regime_state="calm",
        include_technicals=True,
        rsi_14=55.0,
    )
    assert s5 == "Execute now"


def test_classify_action_ticket_ltcg_precedence():
    # Overweight <= 35% with LTCG cliff -> WAIT_FOR_LTCG
    act, prio = classify_action_ticket(
        current_weight_pct=28.0,
        target_weight_pct=20.0,
        current_quantity=100.0,
        max_single_weight_pct=20.0,
        rebalance_band_pct=2.0,
        tax_aware=True,
        has_ltcg_cliff=True,
        tax_saved_by_waiting_inr=4000.0,
        has_inflow_allocation=False,
        is_top3_inflow=False,
    )
    assert act == "WAIT_FOR_LTCG"
    assert prio == "high"

    # Extreme concentration (> 35%) overrides cliff -> TRIM
    act_hi, prio_hi = classify_action_ticket(
        current_weight_pct=42.0,
        target_weight_pct=20.0,
        current_quantity=100.0,
        max_single_weight_pct=20.0,
        rebalance_band_pct=2.0,
        tax_aware=True,
        has_ltcg_cliff=True,
        tax_saved_by_waiting_inr=4000.0,
        has_inflow_allocation=False,
        is_top3_inflow=False,
    )
    assert act_hi == "TRIM"
    assert prio_hi == "high"


def test_portfolio_fit_score_bands_and_renormalization():
    strong = compute_portfolio_fit_score(
        side="BUY",
        avg_correlation=0.15,
        post_trade_weight_pct=12.0,
        max_single_weight_pct=20.0,
        post_trade_sector_weight_pct=25.0,
        max_sector_weight_pct=40.0,
        marginal_vol_delta_pct=-0.8,
        marginal_sharpe_delta=0.05,
        trade_amount_inr=100_000.0,
        adv_20d_inr=50_000_000.0,
        has_ltcg_cliff_violation=False,
        rsi_14=52.0,
        regime_state="calm",
    )
    assert strong["score"] >= 75.0
    assert strong["verdict"] == "Strong Fit"

    # Unmeasurable correlation & risk -> renormalized across 2 measured legs
    partial = compute_portfolio_fit_score(
        side="BUY",
        avg_correlation=None,
        post_trade_weight_pct=10.0,
        max_single_weight_pct=20.0,
        post_trade_sector_weight_pct=20.0,
        max_sector_weight_pct=40.0,
        marginal_vol_delta_pct=None,
        marginal_sharpe_delta=None,
        trade_amount_inr=50_000.0,
        adv_20d_inr=50_000_000.0,
        has_ltcg_cliff_violation=False,
        rsi_14=50.0,
        regime_state="calm",
    )
    assert partial["measured_legs"] == 2
    assert partial["sub_scores"]["diversification_fit"] is None
    assert partial["score"] == pytest.approx(100.0)


def test_quote_indian_leg_cost_uses_bfinance():
    q = quote_indian_leg_cost(
        is_buy=True,
        amount_inr=100_000.0,
        trade_date=date(2025, 1, 15),
        brokerage_pct=0.0,
    )
    assert q["total_inr"] > 0.0
    assert q["stt"] > 0.0
    assert q["stamp_duty"] > 0.0


# ---------------------------------------------------------------------------
# FastAPI Endpoint Integration Tests (SQLite Test DB + Mocked DataService)
# ---------------------------------------------------------------------------


@pytest.fixture
def decision_test_env(monkeypatch):
    """Isolated in-memory SQLite DB + FastAPI TestClient with dependency overrides."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_init())

    stub_frames = {
        "RELIANCE.NS": _make_ohlcv_df(2800.0, seed=11, drift=0.0006, vol=0.016),
        "TCS.NS": _make_ohlcv_df(3800.0, seed=22, drift=0.0005, vol=0.013),
        "HDFCBANK.NS": _make_ohlcv_df(1600.0, seed=33, drift=0.0004, vol=0.014),
        "INFY.NS": _make_ohlcv_df(1500.0, seed=44, drift=0.0005, vol=0.015),
        "ITC.NS": _make_ohlcv_df(450.0, seed=55, drift=0.0004, vol=0.011),
        "SUNPHARMA.NS": _make_ohlcv_df(1800.0, seed=66, drift=0.0007, vol=0.014),
    }
    stub_ds = _StubDataService(stub_frames)

    async def _override_db():
        async with session_factory() as session:
            yield session

    def _override_ds():
        return stub_ds

    async def _stub_regime(_db):
        return {
            "current_regime": "calm",
            "stability_pct": 85.0,
            "crash_veto_applied": False,
            "unavailable_reason": None,
        }

    async def _stub_verified_snapshot(self, ticker, end_date=None, look_back_days=30):
        raise ValueError("offline test stub — fall back to OHLCV technicals")

    monkeypatch.setattr(
        "app.services.decision_engine_service._safe_detect_regime", _stub_regime
    )
    monkeypatch.setattr(
        "app.services.indicators_service.IndicatorsService.verified_snapshot",
        _stub_verified_snapshot,
    )

    app = main_module.app
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_data_service] = _override_ds

    try:
        with TestClient(app) as client:
            yield client, session_factory, stub_ds
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_data_service, None)
        asyncio.run(engine.dispose())


def test_action_plan_empty_portfolio_returns_200(decision_test_env):
    client, _, _ = decision_test_env
    resp = client.post("/api/v1/decisions/action-plan", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "empty_portfolio"
    assert body["tickets"] == []
    assert body["onboarding_note"]
    assert body["model_disclosure"] == MODEL_DISCLOSURE


def test_action_plan_fresh_cash_and_unpriced_holding(decision_test_env):
    client, session_factory, _ = decision_test_env

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.1,
                        ticker="RELIANCE.NS",
                        quantity=150,
                        buy_price=2400.0,
                        last_price=2800.0,
                        market_value=420_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="TCS.NS",
                        quantity=50,
                        buy_price=3500.0,
                        last_price=3800.0,
                        market_value=190_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="HDFCBANK.NS",
                        quantity=100,
                        buy_price=1500.0,
                        last_price=1600.0,
                        market_value=160_000.0,
                        sector="Financials",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="INFY.NS",
                        quantity=80,
                        buy_price=1400.0,
                        last_price=1500.0,
                        market_value=120_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="ITC.NS",
                        quantity=200,
                        buy_price=400.0,
                        last_price=450.0,
                        market_value=90_000.0,
                        sector="FMCG",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="UNPRICED.NS",
                        quantity=10,
                        buy_price=100.0,
                        last_price=None,
                        market_value=None,
                        sector="Other",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={
            "fresh_cash_inr": 100_000.0,
            "max_single_weight": 0.25,
            "target_method": "risk_parity",
            "risk_budget_pct": 10.0,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["model_disclosure"] == MODEL_DISCLOSURE
    assert body["fresh_cash_plan"] is not None
    assert body["fresh_cash_plan"]["deployed_inr"] <= 100_000.0
    assert body["fresh_cash_plan"]["capital_gains_tax_inr"] == 0.0
    assert body["summary"]["recommended_cash_reserve_pct"] >= 0.0
    assert body["before_after_projection"] is not None
    assert "PA-2" in body["before_after_projection"]["basis_note"]

    # Unpriced holding check (zero fabrication)
    unpriced_tickets = [t for t in body["tickets"] if t["ticker"] == "UNPRICED.NS"]
    assert len(unpriced_tickets) == 1
    assert unpriced_tickets[0]["recommended_shares"] is None
    assert any("UNPRICED.NS" in w for w in body["data_quality_warnings"])


def test_action_plan_ltcg_cliff_emits_wait_for_ltcg(decision_test_env):
    client, session_factory, _ = decision_test_env
    today = date.today()
    # Acquired 350 days ago -> ~16 days from LTCG
    cliff_dt = datetime.combine(today - timedelta(days=350), datetime.min.time())

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    # 30% weight (over 20% cap, but <= 35% so WAIT_FOR_LTCG applies)
                    PortfolioPosition(
                        weight=0.1,
                        ticker="RELIANCE.NS",
                        quantity=107,
                        buy_price=2000.0,
                        last_price=2800.0,
                        market_value=299_600.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="TCS.NS",
                        quantity=50,
                        buy_price=3500.0,
                        last_price=3800.0,
                        market_value=190_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="HDFCBANK.NS",
                        quantity=125,
                        buy_price=1500.0,
                        last_price=1600.0,
                        market_value=200_000.0,
                        sector="Financials",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="INFY.NS",
                        quantity=120,
                        buy_price=1400.0,
                        last_price=1500.0,
                        market_value=180_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="ITC.NS",
                        quantity=290,
                        buy_price=400.0,
                        last_price=450.0,
                        market_value=130_500.0,
                        sector="FMCG",
                    ),
                ]
            )
            db.add(
                TaxLot(
                    buy_transaction_id=1,
                    ticker="RELIANCE.NS",
                    acquired_date=cliff_dt,
                    original_quantity=107.0,
                    remaining_quantity=107.0,
                    unit_cost=2000.0,
                    unit_cost_net=2000.0,
                    currency="INR",
                    status="OPEN",
                )
            )
            await db.commit()

    asyncio.run(_seed())

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={"max_single_weight": 0.20, "tax_aware": True, "target_method": "equal_weight"},
    )
    assert resp.status_code == 200
    body = resp.json()
    rel_tickets = [t for t in body["tickets"] if t["ticker"] == "RELIANCE.NS"]
    assert len(rel_tickets) == 1
    rel = rel_tickets[0]
    assert rel["action"] == "WAIT_FOR_LTCG"
    assert rel["estimated_tax_inr"] == 0.0
    assert rel["estimated_tax_if_executed_now_inr"] > 0.0
    assert 1 <= rel["quantitative_drivers"]["ltcg_cliff_days"] <= 30
    assert "Wait" in rel["timing_signal"]
    assert body["summary"]["wait_for_ltcg_count"] == 1


def test_evaluate_trade_buy_modes_and_zero_fabrication(decision_test_env):
    client, session_factory, _ = decision_test_env

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.1,
                        ticker="RELIANCE.NS",
                        quantity=100,
                        buy_price=2400.0,
                        last_price=2800.0,
                        market_value=280_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="TCS.NS",
                        quantity=60,
                        buy_price=3500.0,
                        last_price=3800.0,
                        market_value=228_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="HDFCBANK.NS",
                        quantity=150,
                        buy_price=1500.0,
                        last_price=1600.0,
                        market_value=240_000.0,
                        sector="Financials",
                    ),
                    PortfolioPosition(
                        weight=0.1,
                        ticker="ITC.NS",
                        quantity=500,
                        buy_price=400.0,
                        last_price=450.0,
                        market_value=225_000.0,
                        sector="FMCG",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    # 1. BUY with explicit amount_inr
    r1 = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "SUNPHARMA.NS", "side": "BUY", "amount_inr": 90_000.0},
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["status"] == "ok"
    assert b1["sizing_mode"] == "user_specified"
    assert b1["proposed_shares"] == 50  # 90,000 / 1800
    assert b1["fo_ban_status"] == FO_BAN_STATUS_UNAVAILABLE
    assert b1["timing_check"]["fo_ban_status"] == FO_BAN_STATUS_UNAVAILABLE
    assert b1["model_disclosure"] == MODEL_DISCLOSURE
    assert b1["fit_score"]["verdict"] in {
        "Strong Fit",
        "Moderate Fit (Watch Constraints)",
        "Poor Fit / High Risk",
    }
    assert b1["statutory_costs"]["total_inr"] > 0.0
    assert b1["sizing_caps"]["binding_constraint"] in {
        "inverse_vol_cap",
        "half_kelly_cap",
        "concentration_sector_cap",
        "adv_liquidity_cap",
    }

    # 2. BUY with explicit shares
    r2 = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "SUNPHARMA.NS", "side": "BUY", "shares": 25},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["proposed_shares"] == 25
    assert b2["proposed_amount_inr"] == pytest.approx(45_000.0)

    # 3. Pure sizing mode ("How much should I buy?" — neither amount_inr nor shares)
    r3 = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "SUNPHARMA.NS", "side": "BUY"},
    )
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["sizing_mode"] == "auto_optimal_4cap"
    assert b3["proposed_shares"] == b3["sizing_caps"]["optimal_shares"]

    # 4. Price unavailable returns structured 200 refusal (never 500)
    r4 = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "MISSING_TICKER.NS", "side": "BUY", "amount_inr": 50_000.0},
    )
    assert r4.status_code == 200
    b4 = r4.json()
    assert b4["status"] == "price_unavailable"
    assert b4["fo_ban_status"] == FO_BAN_STATUS_UNAVAILABLE
    assert b4["model_disclosure"] == MODEL_DISCLOSURE


def test_evaluate_trade_sell_fifo_tax_and_oversell(decision_test_env):
    client, session_factory, _ = decision_test_env
    today = date.today()
    cliff_dt = datetime.combine(today - timedelta(days=352), datetime.min.time())

    async def _seed():
        async with session_factory() as db:
            db.add(
                PortfolioPosition(
                    weight=0.1,
                    ticker="RELIANCE.NS",
                    quantity=100,
                    buy_price=2200.0,
                    last_price=2800.0,
                    market_value=280_000.0,
                    sector="Energy",
                )
            )
            db.add(
                TaxLot(
                    buy_transaction_id=1,
                    ticker="RELIANCE.NS",
                    acquired_date=cliff_dt,
                    original_quantity=100.0,
                    remaining_quantity=100.0,
                    unit_cost=2200.0,
                    unit_cost_net=2200.0,
                    currency="INR",
                    status="OPEN",
                )
            )
            await db.commit()

    asyncio.run(_seed())

    # Normal SELL with FIFO tax preview + LTCG cliff warning
    r_sell = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "RELIANCE.NS", "side": "SELL", "shares": 40},
    )
    assert r_sell.status_code == 200
    b_sell = r_sell.json()
    assert b_sell["oversell_warning"] is False
    assert b_sell["tax_preview"] is not None
    # Gain = 40 * (2800 - 2200) = 24,000 -> STCG tax = 4,800
    assert b_sell["tax_preview"]["stcg_gain_inr"] == pytest.approx(24_000.0)
    assert b_sell["tax_preview"]["estimated_stcg_tax_inr"] == pytest.approx(4_800.0)
    assert b_sell["timing_check"]["ltcg_cliff_warning"] is not None
    assert b_sell["timing_check"]["ltcg_cliff_warning"]["tax_saved_by_waiting_inr"] == pytest.approx(
        24_000.0 * 0.075
    )

    # Oversell is flagged cleanly without 500
    r_over = client.post(
        "/api/v1/decisions/evaluate-trade",
        json={"ticker": "RELIANCE.NS", "side": "SELL", "shares": 500},
    )
    assert r_over.status_code == 200
    b_over = r_over.json()
    assert b_over["oversell_warning"] is True
    assert any("exceeds held quantity" in w for w in b_over["warnings"])


def test_action_plan_risk_budget_cash_reserve_and_unpriced_gate(decision_test_env):
    client, session_factory, mock_ds = decision_test_env
    # Give all 3 priced assets distinct volatile histories (>15% vol)
    mock_ds.frames["VOLA.NS"] = _make_ohlcv_df(1000.0, drift=0.0005, vol=0.025, seed=11)
    mock_ds.frames["VOLB.NS"] = _make_ohlcv_df(1000.0, drift=0.0004, vol=0.024, seed=22)
    mock_ds.frames["VOLC.NS"] = _make_ohlcv_df(1000.0, drift=0.0003, vol=0.023, seed=33)

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.33,
                        ticker="VOLA.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.33,
                        ticker="VOLB.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.34,
                        ticker="VOLC.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="Financials",
                    ),
                    # Unpriced holding gets 0 target weight -> must NOT block risk_budget scaling
                    PortfolioPosition(
                        weight=0.0,
                        ticker="NOPRICE.NS",
                        quantity=10,
                        buy_price=100.0,
                        last_price=None,
                        market_value=None,
                        sector="Other",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={
            "target_method": "equal_weight",
            "max_single_weight": 0.40,
            "risk_budget_pct": 8.0,
            "tax_aware": False,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["recommended_cash_reserve_pct"] > 0.0
    assert not any("Risk-budget scaling" in w for w in body["data_quality_warnings"])

    proj = body["before_after_projection"]
    before = proj["before"]
    after = proj["after"]
    assert after["annualized_volatility_pct"] < before["annualized_volatility_pct"]
    assert after["annualized_volatility_pct"] <= 8.5
    assert after["max_single_weight_pct"] < before["max_single_weight_pct"]
    assert after["top_sector_weight_pct"] < before["top_sector_weight_pct"]


def test_action_plan_risk_budget_warns_when_target_lacks_cov(decision_test_env):
    client, session_factory, mock_ds = decision_test_env
    mock_ds.frames["COVA.NS"] = _make_ohlcv_df(1000.0, drift=0.0005, vol=0.02, seed=44)
    mock_ds.frames["COVB.NS"] = _make_ohlcv_df(1000.0, drift=0.0004, vol=0.02, seed=55)
    mock_ds.frames["NOCOV.NS"] = pd.DataFrame()

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.34,
                        ticker="COVA.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.33,
                        ticker="COVB.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.33,
                        ticker="NOCOV.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="FMCG",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={
            "target_method": "equal_weight",
            "max_single_weight": 0.40,
            "risk_budget_pct": 8.0,
            "tax_aware": False,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["recommended_cash_reserve_pct"] == 0.0
    assert any("Risk-budget scaling" in w and "NOCOV.NS" in w for w in body["data_quality_warnings"])


def test_action_plan_reconciles_harvest_with_wait_sell_and_trim(decision_test_env, monkeypatch):
    client, session_factory, mock_ds = decision_test_env
    today = date.today()
    cliff_dt = datetime.combine(today - timedelta(days=350), datetime.min.time())

    # 3 tickers:
    # - WAIT.NS: 30% overweight with STCG cliff -> WAIT_FOR_LTCG
    # - TRIM.NS: 50% overweight with LTCG lots -> TRIM (30% -> 25% = 50 shares)
    # - HOLD1.NS / HOLD2.NS: fill remaining weight
    mock_ds.frames["WAIT.NS"] = _make_ohlcv_df(1000.0, seed=61)
    mock_ds.frames["TRIM.NS"] = _make_ohlcv_df(1000.0, seed=62)
    mock_ds.frames["SELLME.NS"] = _make_ohlcv_df(1000.0, seed=63)
    mock_ds.frames["HOLD1.NS"] = _make_ohlcv_df(1000.0, seed=64)
    mock_ds.frames["HOLD2.NS"] = _make_ohlcv_df(1000.0, seed=65)

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.25,
                        ticker="WAIT.NS",
                        quantity=250,
                        buy_price=500.0,
                        last_price=1000.0,
                        market_value=250_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.40,
                        ticker="TRIM.NS",
                        quantity=400,
                        buy_price=500.0,
                        last_price=1000.0,
                        market_value=400_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.10,
                        ticker="SELLME.NS",
                        quantity=100,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=100_000.0,
                        sector="FMCG",
                    ),
                    PortfolioPosition(
                        weight=0.125,
                        ticker="HOLD1.NS",
                        quantity=125,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=125_000.0,
                        sector="Auto",
                    ),
                    PortfolioPosition(
                        weight=0.125,
                        ticker="HOLD2.NS",
                        quantity=125,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=125_000.0,
                        sector="Pharma",
                    ),
                    TaxLot(
                        buy_transaction_id=1,
                        ticker="WAIT.NS",
                        acquired_date=cliff_dt,
                        original_quantity=250.0,
                        remaining_quantity=250.0,
                        unit_cost=500.0,
                        unit_cost_net=500.0,
                        currency="INR",
                        status="OPEN",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    def _fake_opt(*_args, **_kwargs):
        return {
            "weights": {
                "WAIT.NS": 0.15,
                "TRIM.NS": 0.25,
                "SELLME.NS": 0.0,
                "HOLD1.NS": 0.30,
                "HOLD2.NS": 0.30,
            }
        }

    async def _fake_harvest(*_args, **_kwargs):
        return {
            "ltcg_exemption_used_inr": 0.0,
            "ltcg_125k_harvest_plan": [
                {
                    "ticker": "WAIT.NS",
                    "quantity_to_harvest": 50,
                    "current_price_inr": 1000.0,
                    "trade_value_inr": 50_000.0,
                    "harvested_gain_inr": 25_000.0,
                    "estimated_tax_saved_inr": 3_125.0,
                    "round_trip_statutory_cost_inr": 120.0,
                    "net_benefit_inr": 3_005.0,
                },
                {
                    "ticker": "SELLME.NS",
                    "quantity_to_harvest": 80,
                    "current_price_inr": 1000.0,
                    "trade_value_inr": 80_000.0,
                    "harvested_gain_inr": 40_000.0,
                    "estimated_tax_saved_inr": 5_000.0,
                    "round_trip_statutory_cost_inr": 190.0,
                    "net_benefit_inr": 4_810.0,
                },
                {
                    "ticker": "TRIM.NS",
                    "quantity_to_harvest": 250,
                    "current_price_inr": 1000.0,
                    "trade_value_inr": 250_000.0,
                    "harvested_gain_inr": 100_000.0,
                    "estimated_tax_saved_inr": 12_500.0,
                    "round_trip_statutory_cost_inr": 600.0,
                    "net_benefit_inr": 11_900.0,
                },
            ],
            "tax_loss_harvest_candidates": [
                {
                    "ticker": "WAIT.NS",
                    "loss_class": "STCL",
                    "quantity": 40,
                    "current_price_inr": 1000.0,
                    "unrealized_loss_inr": -10_000.0,
                    "estimated_tax_saved_inr": 2_000.0,
                },
                {
                    "ticker": "SELLME.NS",
                    "loss_class": "STCL",
                    "quantity": 40,
                    "current_price_inr": 1000.0,
                    "unrealized_loss_inr": -10_000.0,
                    "estimated_tax_saved_inr": 2_000.0,
                },
            ],
        }

    from app.services import decision_engine_service as de_mod

    monkeypatch.setattr(de_mod, "optimize_portfolio", _fake_opt)
    monkeypatch.setattr(de_mod, "analyze_tax_harvest", _fake_harvest)

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={
            "target_method": "max_sharpe",
            "max_single_weight": 0.35,
            "tax_aware": True,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    tickets = body["tickets"]

    wait_actions = [t["action"] for t in tickets if t["ticker"] == "WAIT.NS"]
    assert "WAIT_FOR_LTCG" in wait_actions
    assert "HARVEST_LTCG" not in wait_actions
    assert "HARVEST_STCL" not in wait_actions

    sell_actions = [t["action"] for t in tickets if t["ticker"] == "SELLME.NS"]
    assert "SELL" in sell_actions
    assert "HARVEST_LTCG" not in sell_actions
    assert "HARVEST_STCL" not in sell_actions

    trim_tickets = [t for t in tickets if t["ticker"] == "TRIM.NS" and t["action"] == "TRIM"]
    trim_harvest = [t for t in tickets if t["ticker"] == "TRIM.NS" and t["action"] == "HARVEST_LTCG"]
    assert len(trim_tickets) == 1
    assert len(trim_harvest) == 1
    trim_shares = trim_tickets[0]["recommended_shares"]
    assert trim_harvest[0]["recommended_shares"] == 250 - trim_shares
    assert trim_harvest[0]["recommended_shares"] <= 400 - trim_shares


def test_estimate_portfolio_stats_partial_covariance_does_not_distort_sharpe():
    """Uncovered holdings (missing covariance history) must not depress expected_sharpe."""
    from app.services.analytics_engine import AnalyticsEngine
    from app.services.decision_engine_service import _estimate_portfolio_stats

    mu = np.array([0.14, 0.14], dtype=float)
    cov = np.array([[0.04, 0.0], [0.0, 0.04]], dtype=float)
    assets = ["A", "B"]
    sectors = {"A": "Tech", "B": "Finance", "C": "Energy"}
    engine = AnalyticsEngine()

    stats_full = asyncio.run(
        _estimate_portfolio_stats(
            weights_map={"A": 0.5, "B": 0.5},
            sectors_map=sectors,
            mu=mu,
            cov=cov,
            assets=assets,
            analytics_engine=engine,
            risk_free_rate=0.065,
        )
    )
    stats_partial = asyncio.run(
        _estimate_portfolio_stats(
            weights_map={"A": 0.4, "B": 0.4, "C": 0.2},
            sectors_map=sectors,
            mu=mu,
            cov=cov,
            assets=assets,
            analytics_engine=engine,
            risk_free_rate=0.065,
        )
    )

    assert stats_full["expected_sharpe"] == pytest.approx(0.53, abs=0.01)
    assert stats_partial["expected_sharpe"] == stats_full["expected_sharpe"]


def test_action_plan_rejected_harvest_lot_does_not_burn_quota_for_subsequent_lot(
    decision_test_env, monkeypatch
):
    """Skipped LTCG/STCL lots failing post-scaling guards must not burn share quota."""
    client, session_factory, mock_ds = decision_test_env
    mock_ds.frames["HARV.NS"] = _make_ohlcv_df(1000.0, seed=71)
    mock_ds.frames["TRIMH.NS"] = _make_ohlcv_df(1000.0, seed=72)
    mock_ds.frames["HOLD.NS"] = _make_ohlcv_df(1000.0, seed=73)

    async def _seed():
        async with session_factory() as db:
            db.add_all(
                [
                    PortfolioPosition(
                        weight=0.30,
                        ticker="HARV.NS",
                        quantity=90,
                        buy_price=1400.0,
                        last_price=1000.0,
                        market_value=90_000.0,
                        sector="IT",
                    ),
                    PortfolioPosition(
                        weight=0.40,
                        ticker="TRIMH.NS",
                        quantity=120,
                        buy_price=500.0,
                        last_price=1000.0,
                        market_value=120_000.0,
                        sector="Energy",
                    ),
                    PortfolioPosition(
                        weight=0.30,
                        ticker="HOLD.NS",
                        quantity=90,
                        buy_price=900.0,
                        last_price=1000.0,
                        market_value=90_000.0,
                        sector="Finance",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed())

    def _fake_opt(*_args, **_kwargs):
        return {
            "weights": {
                "HARV.NS": 0.30,
                "TRIMH.NS": 0.20,
                "HOLD.NS": 0.50,
            }
        }

    async def _fake_harvest(*_args, **_kwargs):
        return {
            "ltcg_exemption_used_inr": 0.0,
            "ltcg_125k_harvest_plan": [
                # Lot 1: after TRIM consumes part of orig_qty, scaled tax_saved <= rt_cost -> rejected!
                {
                    "ticker": "TRIMH.NS",
                    "quantity_to_harvest": 70,
                    "current_price_inr": 1000.0,
                    "trade_value_inr": 60_000.0,
                    "harvested_gain_inr": 1_200.0,
                    "estimated_tax_saved_inr": 150.0,
                    "round_trip_statutory_cost_inr": 140.0,
                    "net_benefit_inr": 10.0,
                },
                # Lot 2: genuinely profitable lot of the same ticker must still receive full remaining quota.
                {
                    "ticker": "TRIMH.NS",
                    "quantity_to_harvest": 120,
                    "current_price_inr": 1000.0,
                    "trade_value_inr": 100_000.0,
                    "harvested_gain_inr": 50_000.0,
                    "estimated_tax_saved_inr": 6_250.0,
                    "round_trip_statutory_cost_inr": 250.0,
                    "net_benefit_inr": 6_000.0,
                },
            ],
            "tax_loss_harvest_candidates": [
                # Lot 1: passes abs_loss >= 2500, fails tax_saved <= rt_cost -> rejected!
                {
                    "ticker": "HARV.NS",
                    "loss_class": "STCL",
                    "quantity": 90,
                    "current_price_inr": 1000.0,
                    "unrealized_loss_inr": -3_000.0,
                    "estimated_tax_saved_inr": 50.0,
                },
                # Lot 2: profitable STCL lot of the same ticker must still get all 100 shares!
                {
                    "ticker": "HARV.NS",
                    "loss_class": "STCL",
                    "quantity": 90,
                    "current_price_inr": 1000.0,
                    "unrealized_loss_inr": -40_000.0,
                    "estimated_tax_saved_inr": 8_000.0,
                },
            ],
        }

    from app.services import decision_engine_service as de_mod

    monkeypatch.setattr(de_mod, "optimize_portfolio", _fake_opt)
    monkeypatch.setattr(de_mod, "analyze_tax_harvest", _fake_harvest)

    resp = client.post(
        "/api/v1/decisions/action-plan",
        json={
            "target_method": "max_sharpe",
            "max_single_weight": 0.50,
            "tax_aware": True,
        },
    )
    assert resp.status_code == 200, resp.text
    tickets = resp.json()["tickets"]

    stcl_tickets = [t for t in tickets if t["ticker"] == "HARV.NS" and t["action"] == "HARVEST_STCL"]
    assert len(stcl_tickets) == 1
    assert stcl_tickets[0]["recommended_shares"] == 90

    trim_tickets = [t for t in tickets if t["ticker"] == "TRIMH.NS" and t["action"] == "TRIM"]
    ltcg_tickets = [t for t in tickets if t["ticker"] == "TRIMH.NS" and t["action"] == "HARVEST_LTCG"]
    assert len(trim_tickets) == 1
    assert len(ltcg_tickets) == 1
    assert ltcg_tickets[0]["recommended_shares"] == 120 - trim_tickets[0]["recommended_shares"]
