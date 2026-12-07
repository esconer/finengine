"""
Comprehensive async SQLite unit & API tests for W5B-REBAL-TAX:
- Tax- & cost-aware rebalancing trade ticket (inflow-only, bfinance.costs statutory charges, FIFO/position tax)
- Unrealized tax-loss & Rs 1.25L LTCG harvest planner (cliff alerts, LTCG harvest sizing + cost-benefit gate, STCL/LTCL)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import AsyncGenerator

import bfinance.costs as bf_costs
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.ledger import router as ledger_router
from app.api.portfolio import router as portfolio_router
from app.db.database import Base, get_db_session
from app.models.database import PortfolioPosition
from app.services.family_portfolio_service import (
    FamilyPortfolio,
    FamilyPosition,
    ensure_family_portfolio_tables,
)
from app.services.ledger_service import analyze_tax_harvest, record_transaction


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Isolated async SQLite in-memory database with FK enforcement enabled."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """Standalone FastAPI app mounting portfolio and ledger routers."""
    app = FastAPI()
    app.include_router(portfolio_router, prefix="/api/v1/portfolio")
    app.include_router(ledger_router, prefix="/api/v1/ledger")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _seed_two_indian_positions(db: AsyncSession) -> None:
    """Seed RELIANCE.NS (60k) and TCS.NS (40k) = 100k INR total."""
    db.add_all(
        [
            PortfolioPosition(
                ticker="RELIANCE.NS",
                weight=0.60,
                quantity=30.0,
                buy_price=1500.0,
                last_price=2000.0,
                market_value=60000.0,
                region="IN",
                added_on=datetime.now() - timedelta(days=400),
            ),
            PortfolioPosition(
                ticker="TCS.NS",
                weight=0.40,
                quantity=10.0,
                buy_price=3500.0,
                last_price=4000.0,
                market_value=40000.0,
                region="IN",
                added_on=datetime.now() - timedelta(days=100),
            ),
        ]
    )
    await db.commit()


# ---------------------------------------------------------------------------
# 1. Rebalance: inflow_only_inr (0 sells, 0 capital-gains tax)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rebalance_inflow_only_zero_sells_zero_tax(
    db_session: AsyncSession, api_client: AsyncClient
):
    await _seed_two_indian_positions(db_session)
    # Current: RELIANCE 60k (60%), TCS 40k (40%), total 100k.
    # Target 50/50 with Rs 50,000 inflow -> target total 150k -> ideal 75k each.
    # Deficits: RELIANCE = 15k, TCS = 35k (sum = 50k).
    # Inflow allocates 15k to RELIANCE and 35k to TCS, with ZERO sells and ZERO tax!
    resp = await api_client.post(
        "/api/v1/portfolio/rebalance",
        json={
            "new_weights": {"RELIANCE.NS": 0.5, "TCS.NS": 0.5},
            "dry_run": True,
            "include_costs_and_tax": True,
            "inflow_only_inr": 50000.0,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    summary = data["cost_and_tax_summary"]
    assert summary["included"] is True
    assert summary["inflow_only_mode"] is True
    assert summary["inflow_only_inr"] == pytest.approx(50000.0)
    assert summary["total_estimated_tax_inr"] == 0.0
    assert summary["total_statutory_charges_inr"] > 0.0
    assert summary["basis"] == "net_of_statutory_cost_and_fifo_tax"
    assert data["total_sell_inr"] == 0.0
    assert data["total_buy_inr"] == pytest.approx(50000.0, abs=1.0)

    orders_by_ticker = {o["ticker"]: o for o in data["orders"]}
    for o in orders_by_ticker.values():
        assert o["action"] in ("Buy", "Hold")
        assert o["cash_delta"] >= 0.0
        assert o["shares_delta"] >= 0.0
        assert o["estimated_tax_inr"] == 0.0

    assert orders_by_ticker["RELIANCE.NS"]["cash_delta"] == pytest.approx(15000.0, abs=1.0)
    assert orders_by_ticker["TCS.NS"]["cash_delta"] == pytest.approx(35000.0, abs=1.0)


# ---------------------------------------------------------------------------
# 2. Rebalance: statutory costs via bfinance.costs.quote_leg + FIFO tax
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rebalance_statutory_costs_and_fifo_tax(
    db_session: AsyncSession, api_client: AsyncClient
):
    await _seed_two_indian_positions(db_session)
    # Record FIFO TaxLots for RELIANCE.NS:
    # Lot 1 (LTCG, 450d old): 10 shares @ 1000
    # Lot 2 (STCG, 100d old): 20 shares @ 1500
    # Rebalancing RELIANCE from 60k (30 shares @ 2000) to 30k (15 shares @ 2000) sells 15 shares:
    # - 10 shares from Lot 1: gain = 10 * (2000 - 1000) = 10,000 -> LTCG 12.5% = 1,250
    # -  5 shares from Lot 2: gain =  5 * (2000 - 1500) =  2,500 -> STCG 20.0% =   500
    # Total FIFO tax = 1,750 INR.
    today = date.today()
    await record_transaction(
        db_session,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": (today - timedelta(days=450)).isoformat(),
            "quantity": 10.0,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        db_session,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": (today - timedelta(days=100)).isoformat(),
            "quantity": 20.0,
            "price": 1500.0,
            "currency": "INR",
        },
    )

    resp = await api_client.post(
        "/api/v1/portfolio/rebalance",
        json={
            "new_weights": {"RELIANCE.NS": 0.3, "TCS.NS": 0.7},
            "dry_run": True,
            "include_costs_and_tax": True,
            "brokerage_pct": 0.05,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    summary = data["cost_and_tax_summary"]
    assert summary["included"] is True
    assert summary["inflow_only_mode"] is False
    assert summary["inflow_only_inr"] is None
    assert summary["basis"] == "net_of_statutory_cost_and_fifo_tax"
    assert summary["cost_schedule_date"] is not None

    sched_date = date.fromisoformat(summary["cost_schedule_date"])
    expected_sell_charge = round(
        bf_costs.quote_leg(
            bf_costs.DELIVERY_SELL,
            trade_date=sched_date,
            amount=30000.0,
            brokerage_pct=0.05,
        ).total_rupees,
        2,
    )
    expected_buy_charge = round(
        bf_costs.quote_leg(
            bf_costs.DELIVERY_BUY,
            trade_date=sched_date,
            amount=30000.0,
            brokerage_pct=0.05,
        ).total_rupees,
        2,
    )

    orders = {o["ticker"]: o for o in data["orders"]}
    rel = orders["RELIANCE.NS"]
    tcs = orders["TCS.NS"]

    assert rel["action"] == "Sell"
    assert rel["statutory_charges_inr"] == pytest.approx(expected_sell_charge, abs=0.05)
    assert rel["estimated_tax_inr"] == pytest.approx(1750.0, abs=0.05)
    assert rel["net_cash_impact_inr"] == pytest.approx(
        30000.0 - rel["statutory_charges_inr"] - rel["estimated_tax_inr"], abs=0.05
    )

    assert tcs["action"] == "Buy"
    assert tcs["statutory_charges_inr"] == pytest.approx(expected_buy_charge, abs=0.05)
    assert tcs["estimated_tax_inr"] == 0.0
    assert tcs["net_cash_impact_inr"] == pytest.approx(
        -(30000.0 + tcs["statutory_charges_inr"]), abs=0.05
    )

    assert summary["total_statutory_charges_inr"] == pytest.approx(
        expected_sell_charge + expected_buy_charge, abs=0.05
    )
    assert summary["total_estimated_tax_inr"] == pytest.approx(1750.0, abs=0.05)
    assert summary["total_friction_inr"] == pytest.approx(
        summary["total_statutory_charges_inr"] + 1750.0, abs=0.05
    )
    assert summary["total_friction_bps"] > 0.0


@pytest.mark.asyncio
async def test_rebalance_gross_mode_when_include_costs_and_tax_false(
    db_session: AsyncSession, api_client: AsyncClient
):
    await _seed_two_indian_positions(db_session)
    resp = await api_client.post(
        "/api/v1/portfolio/rebalance",
        json={
            "new_weights": {"RELIANCE.NS": 0.3, "TCS.NS": 0.7},
            "dry_run": True,
            "include_costs_and_tax": False,
        },
    )
    assert resp.status_code == 200, resp.text
    summary = resp.json()["cost_and_tax_summary"]
    assert summary["included"] is False
    assert summary["total_statutory_charges_inr"] == 0.0
    assert summary["total_estimated_tax_inr"] == 0.0
    assert summary["total_friction_inr"] == 0.0
    assert summary["basis"] == "gross_of_all_transaction_costs_and_tax"


# ---------------------------------------------------------------------------
# 3. Validation: HTTP 422 on invalid brokerage_pct / inflow_only_inr
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_fields",
    [
        {"brokerage_pct": -0.1},
        {"brokerage_pct": 5.5},
        {"inflow_only_inr": 0.0},
        {"inflow_only_inr": -1000.0},
    ],
)
async def test_rebalance_invalid_cost_or_inflow_returns_422(
    db_session: AsyncSession, api_client: AsyncClient, bad_fields: dict
):
    await _seed_two_indian_positions(db_session)
    payload = {
        "new_weights": {"RELIANCE.NS": 0.5, "TCS.NS": 0.5},
        "dry_run": True,
        **bad_fields,
    }
    resp = await api_client.post("/api/v1/portfolio/rebalance", json=payload)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 4. Tax Harvest Planner: 350-day LTCG cliff alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tax_harvest_ltcg_cliff_alert_350_days(db_session: AsyncSession):
    as_of = date(2026, 6, 15)
    buy_350d = as_of - timedelta(days=350)

    db_session.add(
        PortfolioPosition(
            ticker="INFY.NS",
            weight=1.0,
            quantity=100.0,
            buy_price=1000.0,
            last_price=1500.0,
            market_value=150000.0,
            region="IN",
        )
    )
    await db_session.commit()

    await record_transaction(
        db_session,
        {
            "ticker": "INFY.NS",
            "txn_type": "BUY",
            "trade_date": buy_350d.isoformat(),
            "quantity": 100.0,
            "price": 1000.0,
            "currency": "INR",
        },
    )

    report = await analyze_tax_harvest(db_session, portfolio_id=1, as_of_date=as_of)
    assert report["portfolio_id"] == 1
    assert report["as_of_date"] == as_of.isoformat()
    assert report["financial_year"] == "FY2026-27"
    assert len(report["ltcg_cliff_alerts"]) == 1

    alert = report["ltcg_cliff_alerts"][0]
    assert alert["ticker"] == "INFY.NS"
    assert alert["holding_days"] == 350
    # Sec 2(42A): LTCG requires strictly > 12 calendar months (buy 2025-06-30 -> anniversary 2026-06-30 -> LTCG on 2026-07-01 = 16 days from 2026-06-15)
    assert alert["days_to_ltcg"] == 16
    assert alert["quantity"] == pytest.approx(100.0)
    assert alert["unrealized_gain_inr"] == pytest.approx(50000.0)
    # 50,000 * (0.20 - 0.125) = 3,750.0
    assert alert["tax_saved_by_waiting_inr"] == pytest.approx(3750.0)


# ---------------------------------------------------------------------------
# 5. Tax Harvest Planner: Rs 1.25L LTCG harvest sizing + cost-benefit gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tax_harvest_125k_ltcg_sizing_and_cost_benefit_gate(db_session: AsyncSession):
    as_of = date(2026, 6, 15)
    buy_old = as_of - timedelta(days=500)

    # Stock A (HDFCBANK.NS): 200 shares bought @ 1000, now @ 2000 -> gain 1000/sh (200k total).
    # With fy_realized_ltcg_inr = 25,000, remaining exemption = 100,000 -> exact harvest = 100 shares.
    # Stock B (TINYGAIN.NS): 10 shares bought @ 10000, now @ 10010 -> gain 10/sh (100 total).
    # 12.5% tax saved = Rs 12.50, while round-trip statutory cost on Rs 100,100 is ~Rs 222 -> REJECTED by gate!
    await ensure_family_portfolio_tables(db_session)
    db_session.add(FamilyPortfolio(id=7, name="Test Family Portfolio 7", member_type="Self"))
    await db_session.flush()
    db_session.add_all(
        [
            FamilyPosition(
                portfolio_id=7,
                ticker="HDFCBANK.NS",
                quantity=200.0,
                buy_price=1000.0,
                last_price=2000.0,
                market_value=400000.0,
                currency="INR",
            ),
            FamilyPosition(
                portfolio_id=7,
                ticker="TINYGAIN.NS",
                quantity=10.0,
                buy_price=10000.0,
                last_price=10010.0,
                market_value=100100.0,
                currency="INR",
            ),
        ]
    )
    await db_session.commit()

    await record_transaction(
        db_session,
        {
            "ticker": "TINYGAIN.NS",
            "txn_type": "BUY",
            "trade_date": (buy_old - timedelta(days=10)).isoformat(),
            "quantity": 10.0,
            "price": 10000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        db_session,
        {
            "ticker": "HDFCBANK.NS",
            "txn_type": "BUY",
            "trade_date": buy_old.isoformat(),
            "quantity": 200.0,
            "price": 1000.0,
            "currency": "INR",
        },
    )

    report = await analyze_tax_harvest(
        db_session,
        portfolio_id=7,
        as_of_date=as_of,
        fy_realized_ltcg_inr=25000.0,
        brokerage_pct=0.0,
    )
    assert report["ltcg_exemption_limit_inr"] == 125000.0
    assert report["ltcg_exemption_used_inr"] == 25000.0
    assert report["ltcg_exemption_remaining_inr"] == 100000.0

    plan = report["ltcg_125k_harvest_plan"]
    tickers = [item["ticker"] for item in plan]
    assert "TINYGAIN.NS" not in tickers
    assert tickers == ["HDFCBANK.NS"]

    rec = plan[0]
    assert rec["quantity_to_harvest"] == pytest.approx(100.0)
    assert rec["harvested_gain_inr"] == pytest.approx(100000.0)
    assert rec["estimated_tax_saved_inr"] == pytest.approx(12500.0)
    assert rec["round_trip_statutory_cost_inr"] > 0.0
    assert rec["net_benefit_inr"] == pytest.approx(
        rec["estimated_tax_saved_inr"] - rec["round_trip_statutory_cost_inr"], abs=0.05
    )
    assert rec["net_benefit_inr"] > 0.0


# ---------------------------------------------------------------------------
# 6. Tax Harvest Planner: STCL & LTCL loss harvesting + API route
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tax_harvest_stcl_ltcl_and_api_endpoint(
    db_session: AsyncSession, api_client: AsyncClient
):
    as_of = date(2026, 6, 15)
    db_session.add_all(
        [
            PortfolioPosition(
                ticker="WIPRO.NS",
                weight=0.5,
                quantity=50.0,
                buy_price=600.0,
                last_price=400.0,
                market_value=20000.0,
                region="IN",
            ),
            PortfolioPosition(
                ticker="ITC.NS",
                weight=0.5,
                quantity=100.0,
                buy_price=500.0,
                last_price=420.0,
                market_value=42000.0,
                region="IN",
            ),
        ]
    )
    await db_session.commit()

    # STCL lot: 120 days old, unrealized loss = -10,000
    await record_transaction(
        db_session,
        {
            "ticker": "WIPRO.NS",
            "txn_type": "BUY",
            "trade_date": (as_of - timedelta(days=120)).isoformat(),
            "quantity": 50.0,
            "price": 600.0,
            "currency": "INR",
        },
    )
    # LTCL lot: 400 days old, unrealized loss = -8,000
    await record_transaction(
        db_session,
        {
            "ticker": "ITC.NS",
            "txn_type": "BUY",
            "trade_date": (as_of - timedelta(days=400)).isoformat(),
            "quantity": 100.0,
            "price": 500.0,
            "currency": "INR",
        },
    )

    resp = await api_client.get(
        "/api/v1/ledger/portfolios/1/tax-harvest",
        params={"as_of_date": as_of.isoformat(), "fy_realized_ltcg_inr": 0.0, "brokerage_pct": 0.0},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    expected_keys = {
        "portfolio_id",
        "as_of_date",
        "financial_year",
        "ltcg_exemption_limit_inr",
        "ltcg_exemption_used_inr",
        "ltcg_exemption_remaining_inr",
        "total_potential_tax_saved_inr",
        "ltcg_cliff_alerts",
        "ltcg_125k_harvest_plan",
        "tax_loss_harvest_candidates",
    }
    assert expected_keys.issubset(set(data.keys()))

    candidates = {c["ticker"]: c for c in data["tax_loss_harvest_candidates"]}
    assert set(candidates.keys()) == {"WIPRO.NS", "ITC.NS"}

    wipro = candidates["WIPRO.NS"]
    assert wipro["loss_class"] == "STCL"
    assert wipro["unrealized_loss_inr"] == pytest.approx(-10000.0)
    assert "70" in wipro["set_off_rule"] and "74" in wipro["set_off_rule"]
    assert "STCG" in wipro["set_off_rule"] and "LTCG" in wipro["set_off_rule"]

    itc = candidates["ITC.NS"]
    assert itc["loss_class"] == "LTCL"
    assert itc["unrealized_loss_inr"] == pytest.approx(-8000.0)
    assert "70" in itc["set_off_rule"] and "74" in itc["set_off_rule"]
    assert "LTCG" in itc["set_off_rule"]

    # Invalid brokerage_pct query param returns 422
    bad_resp = await api_client.get(
        "/api/v1/ledger/portfolios/1/tax-harvest",
        params={"brokerage_pct": 9.0},
    )
    assert bad_resp.status_code == 422


@pytest.mark.asyncio
async def test_tax_harvest_portfolio_id_1_prefers_family_portfolio_over_default(
    db_session: AsyncSession,
):
    """When both PortfolioPosition(INFY.NS) and FamilyPortfolio(id=1, TCS.NS) exist,
    analyze_tax_harvest(db, portfolio_id=1) must scope to FamilyPortfolio(1) (TCS.NS), not INFY.NS.
    """
    as_of = date(2026, 6, 15)
    buy_old = as_of - timedelta(days=500)

    await ensure_family_portfolio_tables(db_session)
    db_session.add(
        PortfolioPosition(
            ticker="INFY.NS",
            weight=1.0,
            quantity=100.0,
            buy_price=1000.0,
            last_price=1600.0,
            market_value=160000.0,
            region="IN",
        )
    )
    db_session.add(FamilyPortfolio(id=1, name="Household Primary", member_type="Self"))
    await db_session.flush()
    db_session.add(
        FamilyPosition(
            portfolio_id=1,
            ticker="TCS.NS",
            quantity=50.0,
            buy_price=3000.0,
            last_price=4200.0,
            market_value=210000.0,
            currency="INR",
        )
    )
    await db_session.commit()

    await record_transaction(
        db_session,
        {
            "ticker": "INFY.NS",
            "txn_type": "BUY",
            "trade_date": buy_old.isoformat(),
            "quantity": 100.0,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        db_session,
        {
            "ticker": "TCS.NS",
            "txn_type": "BUY",
            "trade_date": buy_old.isoformat(),
            "quantity": 50.0,
            "price": 3000.0,
            "currency": "INR",
        },
    )

    report = await analyze_tax_harvest(
        db_session,
        portfolio_id=1,
        as_of_date=as_of,
        fy_realized_ltcg_inr=0.0,
        brokerage_pct=0.0,
    )
    harvest_tickers = [item["ticker"] for item in report["ltcg_125k_harvest_plan"]]
    assert harvest_tickers == ["TCS.NS"]
