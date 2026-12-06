"""Regression tests for release-audit backend fixes (P1-1, P1-2, P1-4, P2-1, P2-2, P2-3)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Dict, Optional
import warnings

import numpy as np
import pandas as pd
from pydantic import BaseModel
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.responses import Response

from app.api.portfolio import _estimate_sell_tax_inr
from app.db.database import Base
from app.models.database import PortfolioPosition
from app.services.decision_engine_service import (
    ActionPlanRequest,
    EvaluateTradeRequest,
    build_action_plan,
    compute_four_cap_sizing,
    compute_portfolio_fit_score,
    evaluate_trade,
    simulate_fifo_sell_lots,
)
import main as main_module


def _make_ohlcv_df(
    base_price: float,
    seed: int,
    days: int = 120,
    daily_volume: int = 500_000,
    end_date: Optional[date] = None,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    end_d = end_date or date(2026, 6, 1)
    idx = pd.bdate_range(end=end_d, periods=days)
    rets = rng.normal(loc=0.0004, scale=0.015, size=days)
    prices = base_price * np.cumprod(1.0 + rets)
    prices = prices * (base_price / prices[-1])
    return pd.DataFrame(
        {
            "open": prices,
            "high": prices * 1.01,
            "low": prices * 0.99,
            "close": prices,
            "volume": np.full(days, daily_volume, dtype=float),
        },
        index=idx,
    )


class _StubDataService:
    def __init__(self, frames: Dict[str, Optional[pd.DataFrame]]):
        self.frames = frames

    async def fetch_historical_data(
        self,
        ticker: str,
        start: str,
        end: str,
        force_refresh: bool = False,
        source_order=None,
    ) -> Optional[pd.DataFrame]:
        return self.frames.get(ticker)

    async def fetch_quote(self, ticker: str):
        return None


async def _make_memory_session() -> tuple[AsyncSession, object]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    return session_factory(), engine


# ---------------------------------------------------------------------------
# P1-1: Empty Portfolio Blank-Amount BUY
# ---------------------------------------------------------------------------


def test_p1_1_four_cap_sizing_empty_portfolio_does_not_use_adv_fallback():
    res = compute_four_cap_sizing(
        price_inr=1341.60,
        portfolio_value_inr=0.0,
        current_ticker_weight=0.0,
        current_sector_weight=0.0,
        max_single_weight=0.25,
        max_sector_weight=0.35,
        effective_positions=1.0,
        portfolio_vol=None,
        asset_vol=0.22,
        asset_mu=0.14,
        obs_count=120,
        adv_20d_inr=22_690_574_299.10,
    )
    assert res["binding_constraint"] == "empty_portfolio"
    assert res["optimal_amount_inr"] is None
    assert res["optimal_shares"] is None
    # Display value for ADV cap is still preserved
    assert res["caps"]["adv_liquidity_cap"]["amount_inr"] == pytest.approx(2_269_057_429.91)
    assert res["caps"]["adv_liquidity_cap"]["weight_pct"] is None


@pytest.mark.asyncio
async def test_p1_1_evaluate_trade_blank_buy_empty_portfolio_returns_zero_shares():
    session, engine = await _make_memory_session()
    try:
        stub = _StubDataService(
            {"RELIANCE.NS": _make_ohlcv_df(1341.60, seed=11, daily_volume=16_900_000)}
        )
        req = EvaluateTradeRequest(ticker="RELIANCE.NS", side="BUY")
        res = await evaluate_trade(session, req, data_service=stub, as_of_date=date(2026, 6, 1))
        assert res["status"] == "ok"
        assert res["proposed_shares"] == 0
        assert res["proposed_amount_inr"] == 0.0
        assert res["sizing_caps"]["binding_constraint"] == "empty_portfolio"
        assert any("insufficient portfolio capital base" in w.lower() for w in res["warnings"])
    finally:
        await session.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-2: IT Act Sec 2(42A) Calendar Anniversary in portfolio._estimate_sell_tax_inr
# ---------------------------------------------------------------------------


def test_p1_2_estimate_sell_tax_sec_2_42a_leap_year_and_anniversary():
    pos = SimpleNamespace(buy_price=100.0, added_on=datetime(2024, 1, 15))
    lot = SimpleNamespace(
        remaining_quantity=10.0,
        unit_cost=100.0,
        currency="INR",
        acquired_date=datetime(2024, 1, 15),
    )
    # 2024 is a leap year: 2024-01-15 -> 2025-01-15 is 366 days, STILL STCG (20%)
    tax_on_anniversary = _estimate_sell_tax_inr(
        sell_qty=10.0,
        price_inr=200.0,
        fx_rate_to_inr=1.0,
        pos=pos,
        open_lots=[lot],
        as_of_date=date(2025, 1, 15),
    )
    assert tax_on_anniversary == pytest.approx(200.0)  # 1000 * 20%

    # One day after anniversary (2025-01-16): LTCG (12.5%)
    tax_after_anniversary = _estimate_sell_tax_inr(
        sell_qty=10.0,
        price_inr=200.0,
        fx_rate_to_inr=1.0,
        pos=pos,
        open_lots=[lot],
        as_of_date=date(2025, 1, 16),
    )
    assert tax_after_anniversary == pytest.approx(125.0)  # 1000 * 12.5%

    # Fallback position added_on path (no open_lots) on exact anniversary -> STCG (20%)
    tax_fallback_anniversary = _estimate_sell_tax_inr(
        sell_qty=10.0,
        price_inr=200.0,
        fx_rate_to_inr=1.0,
        pos=pos,
        open_lots=[],
        as_of_date=date(2025, 1, 15),
    )
    assert tax_fallback_anniversary == pytest.approx(200.0)


# ---------------------------------------------------------------------------
# P1-4: Intra-Order Loss Netting + Sec 70(2) Set-Off
# ---------------------------------------------------------------------------


def test_p1_4_simulate_fifo_sell_lots_intra_order_netting_and_sec_70_2():
    as_of = date(2026, 6, 1)

    # 1. +10,000 STCG and -10,000 STCL in same order -> net 0 tax
    lots_stcg_net = [
        {"id": 1, "remaining_quantity": 100.0, "unit_cost": 100.0, "acquired_date": date(2026, 1, 10)},
        {"id": 2, "remaining_quantity": 100.0, "unit_cost": 300.0, "acquired_date": date(2026, 2, 10)},
    ]
    res_net = simulate_fifo_sell_lots(200.0, 200.0, lots_stcg_net, as_of)
    assert res_net["stcg_gain_inr"] == 0.0
    assert res_net["estimated_stcg_tax_inr"] == 0.0
    assert res_net["total_estimated_tax_inr"] == 0.0

    # 2. Sec 70(2): -10,000 STCL offsets +25,000 LTCG -> taxable LTCG = 15,000 * 12.5% = 1,875
    lots_sec70 = [
        {"id": 1, "remaining_quantity": 100.0, "unit_cost": 300.0, "acquired_date": date(2026, 1, 10)},  # -10k STCL
        {"id": 2, "remaining_quantity": 250.0, "unit_cost": 100.0, "acquired_date": date(2024, 1, 10)},  # +25k LTCG
    ]
    res_sec70 = simulate_fifo_sell_lots(350.0, 200.0, lots_sec70, as_of)
    assert res_sec70["stcg_gain_inr"] == -10000.0
    assert res_sec70["ltcg_gain_inr"] == 25000.0
    assert res_sec70["estimated_stcg_tax_inr"] == 0.0
    assert res_sec70["estimated_ltcg_tax_inr"] == pytest.approx(1875.0)
    assert res_sec70["total_estimated_tax_inr"] == pytest.approx(1875.0)

    # 3. Sec 70(3): LTCL does NOT offset STCG (+10k STCG, -10k LTCL -> 2,000 STCG tax)
    lots_no_ltcl_offset = [
        {"id": 1, "remaining_quantity": 100.0, "unit_cost": 100.0, "acquired_date": date(2026, 1, 10)},  # +10k STCG
        {"id": 2, "remaining_quantity": 100.0, "unit_cost": 300.0, "acquired_date": date(2024, 1, 10)},  # -10k LTCL
    ]
    res_no_offset = simulate_fifo_sell_lots(200.0, 200.0, lots_no_ltcl_offset, as_of)
    assert res_no_offset["estimated_stcg_tax_inr"] == pytest.approx(2000.0)
    assert res_no_offset["estimated_ltcg_tax_inr"] == 0.0


def test_p1_4_estimate_sell_tax_inr_intra_order_netting_and_sec_70_2():
    as_of = date(2026, 6, 1)
    pos = SimpleNamespace(buy_price=100.0, added_on=datetime(2025, 1, 1))

    # +10k STCG and -10k STCL -> 0 tax
    lots_net = [
        SimpleNamespace(remaining_quantity=100.0, unit_cost=100.0, currency="INR", acquired_date=datetime(2026, 1, 10)),
        SimpleNamespace(remaining_quantity=100.0, unit_cost=300.0, currency="INR", acquired_date=datetime(2026, 2, 10)),
    ]
    assert _estimate_sell_tax_inr(200.0, 200.0, 1.0, pos, lots_net, as_of) == 0.0

    # -10k STCL and +25k LTCG -> (25k - 10k) * 12.5% = 1875.0
    lots_sec70 = [
        SimpleNamespace(remaining_quantity=100.0, unit_cost=300.0, currency="INR", acquired_date=datetime(2026, 1, 10)),
        SimpleNamespace(remaining_quantity=250.0, unit_cost=100.0, currency="INR", acquired_date=datetime(2024, 1, 10)),
    ]
    assert _estimate_sell_tax_inr(350.0, 200.0, 1.0, pos, lots_sec70, as_of) == pytest.approx(1875.0)


# ---------------------------------------------------------------------------
# P2-1: Unpriced Holdings Excluded from equal_weight & Assigned HOLD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_1_action_plan_excludes_unpriced_holding_from_equal_weight():
    session, engine = await _make_memory_session()
    try:
        session.add_all(
            [
                PortfolioPosition(
                    ticker="TCS.NS",
                    weight=0.5,
                    quantity=20.0,
                    buy_price=3500.0,
                    last_price=3700.0,
                    sector="IT",
                ),
                PortfolioPosition(
                    ticker="RELIANCE.NS",
                    weight=0.5,
                    quantity=50.0,
                    buy_price=1300.0,
                    last_price=1480.0,
                    sector="Energy",
                ),
                PortfolioPosition(
                    ticker="UNPRICED_X.NS",
                    weight=0.0,
                    quantity=10.0,
                    buy_price=100.0,
                    last_price=0.0,
                    sector="Unknown",
                ),
            ]
        )
        await session.commit()

        # Short history forces equal_weight fallback
        stub = _StubDataService({"TCS.NS": None, "RELIANCE.NS": None, "UNPRICED_X.NS": None})
        req = ActionPlanRequest(
            target_method="equal_weight",
            max_single_weight=0.50,
            include_technicals=False,
            tax_aware=False,
        )
        res = await build_action_plan(session, req, data_service=stub, as_of_date=date(2026, 6, 1))
        tickets_by_tk = {t["ticker"]: t for t in res["tickets"]}

        unpriced_ticket = tickets_by_tk["UNPRICED_X.NS"]
        assert unpriced_ticket["action"] == "HOLD"
        assert unpriced_ticket["priority"] == "low"
        assert unpriced_ticket["target_weight_pct"] == 0.0
        assert unpriced_ticket["recommended_shares"] is None
        assert unpriced_ticket["delta_inr"] == 0.0

        # Priced holdings split 100% evenly (50% each, not 33.33% each)
        assert tickets_by_tk["TCS.NS"]["target_weight_pct"] == pytest.approx(50.0)
        assert tickets_by_tk["RELIANCE.NS"]["target_weight_pct"] == pytest.approx(50.0)
        assert any("UNPRICED_X.NS" in w for w in res["data_quality_warnings"])
    finally:
        await session.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# P2-2: Oversell Penalized Below 50 ("Poor Fit / High Risk")
# ---------------------------------------------------------------------------


def test_p2_2_fit_score_caps_below_50_on_oversell():
    res = compute_portfolio_fit_score(
        side="SELL",
        avg_correlation=0.0,
        post_trade_weight_pct=0.0,
        max_single_weight_pct=25.0,
        post_trade_sector_weight_pct=0.0,
        max_sector_weight_pct=35.0,
        marginal_vol_delta_pct=-2.0,
        marginal_sharpe_delta=0.5,
        trade_amount_inr=10000.0,
        adv_20d_inr=1_000_000_000.0,
        has_ltcg_cliff_violation=False,
        rsi_14=50.0,
        regime_state="normal",
        oversell_warning=True,
    )
    assert res["score"] < 50.0
    assert res["verdict"] == "Poor Fit / High Risk"


@pytest.mark.asyncio
async def test_p2_2_evaluate_trade_oversell_poor_fit():
    session, engine = await _make_memory_session()
    try:
        session.add(
            PortfolioPosition(
                ticker="RELIANCE.NS",
                weight=1.0,
                quantity=50.0,
                buy_price=1200.0,
                last_price=1350.0,
                sector="Energy",
            )
        )
        await session.commit()

        stub = _StubDataService({"RELIANCE.NS": _make_ohlcv_df(1350.0, seed=7)})
        req = EvaluateTradeRequest(ticker="RELIANCE.NS", side="SELL", shares=100)
        res = await evaluate_trade(session, req, data_service=stub, as_of_date=date(2026, 6, 1))
        assert res["oversell_warning"] is True
        assert res["fit_score"]["score"] < 50.0
        assert res["fit_score"]["verdict"] == "Poor Fit / High Risk"
    finally:
        await session.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# P2-3: FinEngineORJSONResponse Direct Response Subclass (No DeprecationWarning)
# ---------------------------------------------------------------------------


def test_p2_3_finengine_orjson_response_no_deprecation_and_custom_types():
    class _SampleModel(BaseModel):
        label: str
        val: int

    assert issubclass(main_module.FinEngineORJSONResponse, Response)
    assert main_module.FinEngineORJSONResponse.media_type == "application/json"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        resp = main_module.FinEngineORJSONResponse(
            content={
                "np_float": np.float64(3.14),
                "np_nan": np.float64("nan"),
                "dec": Decimal("12.34"),
                "day": date(2026, 12, 5),
                "model": _SampleModel(label="ok", val=7),
            }
        )
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []

    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["np_float"] == pytest.approx(3.14)
    assert payload["np_nan"] is None
    assert payload["dec"] == pytest.approx(12.34)
    assert payload["day"] == "2026-12-05"
    assert payload["model"] == {"label": "ok", "val": 7}
