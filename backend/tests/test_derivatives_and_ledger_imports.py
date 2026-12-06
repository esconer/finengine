"""
Offline unit & FastAPI TestClient tests for:
1. Options & Derivatives Desk (BSM Greeks, IV solver, option chain PCR/Max Pain, multi-leg payoff)
2. Corporate Actions (SPLIT, BONUS, DEMERGER) & Indian Tax Schedule (STCG/LTCG, 31-Jan-2018 grandfathering, Rs 1.25L exemption)
3. Local Tradebook CSV Importers (Zerodha Kite, Groww, Generic FinEngine CSV)
"""

from __future__ import annotations

from datetime import date
import json
import math
from typing import AsyncGenerator
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.derivatives import router as derivatives_router
from app.api.ledger import router as ledger_router
from app.db.database import Base, get_db_session
from app.services.derivatives_service import DerivativesService
from app.services.ledger_service import (
    apply_corporate_action,
    compute_portfolio_xirr,
    generate_indian_tax_report,
    record_transaction,
)
from app.services.tradebook_importer import (
    TradebookImportError,
    detect_csv_format,
    parse_tradebook_csv,
)


@pytest_asyncio.fixture
async def ledger_db() -> AsyncGenerator[AsyncSession, None]:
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
async def api_client(ledger_db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """Standalone FastAPI app mounting both derivatives and ledger routers."""
    app = FastAPI()
    app.include_router(derivatives_router, prefix="/api/v1/derivatives")
    app.include_router(ledger_router, prefix="/api/v1/portfolio")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield ledger_db

    app.dependency_overrides[get_db_session] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ---------------------------------------------------------------------------
# 1. Black-Scholes-Merton Greeks & Implied Volatility
# ---------------------------------------------------------------------------


def test_bsm_put_call_parity_and_greeks_invariants():
    S, K, T, r, sigma = 24000.0, 24000.0, 30.0 / 365.0, 0.065, 0.18
    call = DerivativesService.bs_price_greeks(S, K, T, r, sigma, "call")
    put = DerivativesService.bs_price_greeks(S, K, T, r, sigma, "put")

    # Put-Call Parity: C - P = S - K * exp(-rT)
    lhs = call["price"] - put["price"]
    rhs = S - K * math.exp(-r * T)
    assert lhs == pytest.approx(rhs, abs=1e-4)

    # Delta relationship: call_delta - put_delta == 1 (for q=0)
    assert 0.5 < call["delta"] < 0.6
    assert -0.5 < put["delta"] < -0.4
    assert call["delta"] - put["delta"] == pytest.approx(1.0, abs=1e-5)

    # Gamma & Vega identical for call and put at same strike/expiry
    assert call["gamma"] > 0
    assert call["gamma"] == pytest.approx(put["gamma"], abs=1e-7)
    assert call["vega"] > 0
    assert call["vega"] == pytest.approx(put["vega"], abs=1e-5)

    # Theta negative for ATM long options; rho positive for call, negative for put
    assert call["theta"] < 0
    assert put["theta"] < 0
    assert call["rho"] > 0
    assert put["rho"] < 0


def test_bsm_expiry_and_nan_safety():
    # At expiry T=0
    itm_call = DerivativesService.bs_price_greeks(105.0, 100.0, 0.0, 0.065, 0.2, "CE")
    assert itm_call["price"] == pytest.approx(5.0)
    assert itm_call["delta"] == pytest.approx(1.0)
    assert itm_call["gamma"] == 0.0

    otm_put = DerivativesService.bs_price_greeks(105.0, 100.0, 0.0, 0.065, 0.2, "PE")
    assert otm_put["price"] == 0.0
    assert otm_put["delta"] == 0.0

    # Strict NaN/Inf rejection
    with pytest.raises(ValueError):
        DerivativesService.bs_price_greeks(float("nan"), 100.0, 0.25, 0.065, 0.2, "call")
    with pytest.raises(ValueError):
        DerivativesService.bs_price_greeks(100.0, 100.0, 0.25, 0.065, float("inf"), "call")


def test_implied_volatility_roundtrip_and_arbitrage_bounds():
    for opt_type in ("call", "put"):
        for strike, true_iv in [(90.0, 0.15), (100.0, 0.28), (115.0, 0.45)]:
            priced = DerivativesService.bs_price_greeks(100.0, strike, 0.5, 0.065, true_iv, opt_type)
            solved = DerivativesService.implied_volatility(
                priced["price"], 100.0, strike, 0.5, 0.065, opt_type
            )
            assert solved is not None
            assert solved == pytest.approx(true_iv, abs=1e-5)

    # Price below discounted intrinsic returns None cleanly (not NaN)
    assert DerivativesService.implied_volatility(1.0, 100.0, 80.0, 0.5, 0.065, "call") is None
    # Price above spot for call returns None cleanly
    assert DerivativesService.implied_volatility(105.0, 100.0, 100.0, 0.5, 0.065, "call") is None


# ---------------------------------------------------------------------------
# 2. Option Chain Enrichment (PCR, Max Pain, Greeks/IV) & Offline Fallback
# ---------------------------------------------------------------------------


def test_option_chain_enrichment_pcr_and_max_pain():
    calls_raw = [
        {"strike": 23800, "last_price": 420.0, "open_interest": 1000, "volume": 500},
        {"strike": 24000, "last_price": 175.0, "open_interest": 5000, "volume": 2000},
        {"strike": 24200, "last_price": 80.0, "open_interest": 4000, "volume": 1500},
    ]
    puts_raw = [
        {"strike": 23800, "last_price": 65.0, "open_interest": 4000, "volume": 1200},
        {"strike": 24000, "last_price": 135.0, "open_interest": 6000, "volume": 2800},
        {"strike": 24200, "last_price": 250.0, "open_interest": 2000, "volume": 800},
    ]
    chain = DerivativesService.enrich_option_chain(
        symbol="NIFTY.NS",
        spot=24000.0,
        calls_raw=calls_raw,
        puts_raw=puts_raw,
        expiry="2025-03-27",
        risk_free_rate=0.065,
        as_of=date(2025, 2, 25),
    )

    assert chain["status"] == "ok"
    assert chain["symbol"] == "NIFTY"
    # PCR OI = (4000 + 6000 + 2000) / (1000 + 5000 + 4000) = 12000 / 10000 = 1.2
    assert chain["pcr_oi"] == pytest.approx(1.2, abs=1e-6)
    # PCR Volume = (1200 + 2800 + 800) / (500 + 2000 + 1500) = 4800 / 4000 = 1.2
    assert chain["pcr_volume"] == pytest.approx(1.2, abs=1e-6)
    # Pain at 23800: puts = 6000*200 + 2000*400 = 2,000,000
    # Pain at 24000: calls = 1000*200 = 200,000; puts = 2000*200 = 400,000 -> total 600,000 (minimum!)
    # Pain at 24200: calls = 1000*400 + 5000*200 = 1,400,000
    assert chain["max_pain_strike"] == pytest.approx(24000.0)

    # Every call/put row is enriched with finite IV and Greeks
    for row in chain["calls"] + chain["puts"]:
        assert row["implied_volatility"] is not None
        assert math.isfinite(row["delta"])
        assert math.isfinite(row["gamma"])
        assert math.isfinite(row["vega"])
        assert math.isfinite(row["theta"])


# ---------------------------------------------------------------------------
# 3. Multi-Leg Strategy Payoff Calculator (Iron Condor & Long Straddle)
# ---------------------------------------------------------------------------


def test_strategy_payoff_iron_condor():
    # Iron Condor around spot 24000 (lot_size=25):
    # Long 23600 PE @ 30, Short 23800 PE @ 70, Short 24200 CE @ 70, Long 24400 CE @ 30
    # Net credit per unit = (70 + 70) - (30 + 30) = 80 -> * 25 = +2000
    # Wing width = 200 -> max loss per unit = -(200 - 80) = -120 -> * 25 = -3000
    # Breakevens: 23800 - 80 = 23720 and 24200 + 80 = 24280
    legs = [
        {"option_type": "put", "side": "long", "strike": 23600, "premium": 30, "quantity": 1, "lot_size": 25},
        {"option_type": "put", "side": "short", "strike": 23800, "premium": 70, "quantity": 1, "lot_size": 25},
        {"option_type": "call", "side": "short", "strike": 24200, "premium": 70, "quantity": 1, "lot_size": 25},
        {"option_type": "call", "side": "long", "strike": 24400, "premium": 30, "quantity": 1, "lot_size": 25},
    ]
    res = DerivativesService.calculate_strategy_payoff(spot=24000.0, legs=legs, spot_range_pct=0.10, points=81)

    assert len(res["spot_grid"]) == 81
    assert len(res["expiry_payoff"]) == 81
    assert res["net_premium"] == pytest.approx(2000.0)
    assert res["net_premium_type"] == "credit"
    assert res["max_profit_unlimited"] is False
    assert res["max_loss_unlimited"] is False
    assert res["max_profit"] == pytest.approx(2000.0)
    assert res["max_loss"] == pytest.approx(-3000.0)
    assert res["breakevens"] == pytest.approx([23720.0, 24280.0], abs=1e-4)


def test_strategy_payoff_long_straddle():
    # Long 24000 CE @ 150 + Long 24000 PE @ 130 (lot_size=1)
    # Net debit = -280, max loss = -280, max profit unlimited, breakevens = [23720, 24280]
    legs = [
        {"option_type": "CE", "side": "buy", "strike": 24000, "premium": 150, "quantity": 1},
        {"option_type": "PE", "side": "buy", "strike": 24000, "premium": 130, "quantity": 1},
    ]
    res = DerivativesService.calculate_strategy_payoff(spot=24000.0, legs=legs)

    assert res["net_premium"] == pytest.approx(-280.0)
    assert res["net_premium_type"] == "debit"
    assert res["max_profit"] is None
    assert res["max_profit_unlimited"] is True
    assert res["max_loss"] == pytest.approx(-280.0)
    assert res["max_loss_unlimited"] is False
    assert res["breakevens"] == pytest.approx([23720.0, 24280.0], abs=1e-4)


# ---------------------------------------------------------------------------
# 4. Derivatives FastAPI Endpoints (TestClient)
# ---------------------------------------------------------------------------


def test_derivatives_fastapi_endpoints():
    app = FastAPI()
    app.include_router(derivatives_router, prefix="/api/v1/derivatives")
    client = TestClient(app)

    # POST /greeks (single)
    resp = client.post(
        "/api/v1/derivatives/greeks",
        json={
            "spot": 24000,
            "strike": 24000,
            "time_to_expiry": 30 / 365,
            "risk_free_rate": 0.065,
            "volatility": 0.18,
            "option_type": "call",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["price"] > 0
    assert 0.4 < body["delta"] < 0.7

    # POST /greeks (batch with IV solve from market_price)
    batch_resp = client.post(
        "/api/v1/derivatives/greeks",
        json={
            "items": [
                {
                    "spot": 24000,
                    "strike": 24000,
                    "time_to_expiry": 30 / 365,
                    "risk_free_rate": 0.065,
                    "market_price": body["price"],
                    "option_type": "call",
                },
                {
                    "spot": 24000,
                    "strike": 23800,
                    "time_to_expiry": 30 / 365,
                    "risk_free_rate": 0.065,
                    "volatility": 0.20,
                    "option_type": "put",
                },
            ]
        },
    )
    assert batch_resp.status_code == 200
    batch_data = batch_resp.json()
    assert batch_data["count"] == 2
    assert batch_data["results"][0]["implied_volatility"] == pytest.approx(0.18, abs=1e-4)

    # POST /payoff
    payoff_resp = client.post(
        "/api/v1/derivatives/payoff",
        json={
            "spot": 24000,
            "legs": [
                {"option_type": "call", "side": "long", "strike": 24000, "premium": 150},
                {"option_type": "put", "side": "long", "strike": 24000, "premium": 130},
            ],
        },
    )
    assert payoff_resp.status_code == 200
    assert payoff_resp.json()["breakevens"] == pytest.approx([23720.0, 24280.0], abs=1e-4)

    # GET /chain/{symbol} offline graceful fallback (mock both bfinance & lake unavailable)
    with patch.object(DerivativesService, "_fetch_bfinance_chain_sync", return_value=None), patch(
        "app.services.derivatives_service.MarketDataGateway.get_derivatives_summary",
        new=AsyncMock(return_value={"option_chain": []}),
    ):
        chain_resp = client.get("/api/v1/derivatives/chain/NIFTY?risk_free_rate=0.065")
        assert chain_resp.status_code == 200
        cdata = chain_resp.json()
        assert cdata["status"] == "unavailable"
        assert cdata["symbol"] == "NIFTY"


# ---------------------------------------------------------------------------
# 5. Corporate Actions: SPLIT, BONUS, DEMERGER (preserving XIRR cashflows)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corporate_actions_split_bonus_demerger(ledger_db: AsyncSession):
    # Buy 100 RELIANCE.NS @ 2000 on 2022-01-10 (total cost = 200,000)
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2022-01-10",
            "quantity": 100,
            "price": 2000.0,
            "currency": "INR",
        },
    )
    xirr_before = await compute_portfolio_xirr(ledger_db, current_market_value=250000.0, as_of="2024-01-10")

    # 1) 5:1 SPLIT on 2022-06-01 -> 500 shares @ 400
    split_res = await apply_corporate_action(
        ledger_db, "default", "RELIANCE.NS", "SPLIT", ratio=5.0, effective_date="2022-06-01"
    )
    assert split_res["lots"][0]["remaining_quantity"] == pytest.approx(500.0)
    assert split_res["lots"][0]["unit_cost"] == pytest.approx(400.0)

    # 2) 1:1 BONUS on 2023-01-10 (Indian IT Act Sec 55(2)(aa)(iiia) & Sec 2(42A)):
    # Original lot stays 500 @ 400 (acquired 2022-01-10); new bonus lot is 500 @ 0.0 (acquired 2023-01-10)
    bonus_res = await apply_corporate_action(
        ledger_db, "default", "RELIANCE.NS", "BONUS", ratio=1.0, effective_date="2023-01-10"
    )
    assert len(bonus_res["lots"]) == 2
    assert bonus_res["lots"][0]["remaining_quantity"] == pytest.approx(500.0)
    assert bonus_res["lots"][0]["unit_cost"] == pytest.approx(400.0)
    assert bonus_res["lots"][0]["acquired_date"].startswith("2022-01-10")
    assert bonus_res["lots"][1]["remaining_quantity"] == pytest.approx(500.0)
    assert bonus_res["lots"][1]["unit_cost"] == pytest.approx(0.0)
    assert bonus_res["lots"][1]["acquired_date"].startswith("2023-01-10")

    # 3) DEMERGER on 2023-07-20: 1:1 JIOFIN.NS with 5% cost allocation
    # Parent retains 95% -> Lot 0: 500 @ 380 (190,000), Lot 1 (bonus): 500 @ 0 (0)
    # Demerged gets 5%  -> Lot 0: 500 @ 20 (10,000, acquired 2022-01-10),
    #                      Lot 1: 500 @ 0  (0, acquired 2023-01-10)
    dem_res = await apply_corporate_action(
        ledger_db,
        "default",
        "RELIANCE.NS",
        "DEMERGER",
        ratio=1.0,
        effective_date="2023-07-20",
        cost_allocation_pct=5.0,
        demerged_ticker="JIOFIN.NS",
    )
    assert len(dem_res["parent_lots"]) == 2
    assert dem_res["parent_lots"][0]["remaining_quantity"] == pytest.approx(500.0)
    assert dem_res["parent_lots"][0]["unit_cost"] == pytest.approx(380.0)
    assert dem_res["parent_lots"][1]["remaining_quantity"] == pytest.approx(500.0)
    assert dem_res["parent_lots"][1]["unit_cost"] == pytest.approx(0.0)
    assert len(dem_res["demerged_lots"]) == 2
    assert dem_res["demerged_lots"][0]["remaining_quantity"] == pytest.approx(500.0)
    assert dem_res["demerged_lots"][0]["unit_cost"] == pytest.approx(20.0)
    assert dem_res["demerged_lots"][0]["acquired_date"].startswith("2022-01-10")
    assert dem_res["demerged_lots"][1]["remaining_quantity"] == pytest.approx(500.0)
    assert dem_res["demerged_lots"][1]["unit_cost"] == pytest.approx(0.0)
    assert dem_res["demerged_lots"][1]["acquired_date"].startswith("2023-01-10")

    # Total cost basis strictly conserved across all lots
    parent_cost = sum(lot["remaining_quantity"] * lot["unit_cost"] for lot in dem_res["parent_lots"])
    demerged_cost = sum(lot["remaining_quantity"] * lot["unit_cost"] for lot in dem_res["demerged_lots"])
    assert parent_cost + demerged_cost == pytest.approx(200000.0)

    # Historical XIRR cashflows completely uncorrupted
    xirr_after = await compute_portfolio_xirr(ledger_db, current_market_value=250000.0, as_of="2024-01-10")
    assert xirr_after["xirr"] == pytest.approx(xirr_before["xirr"], abs=1e-9)

    # Subsequent SELL of 1000 JIOFIN.NS on 2023-09-01 splits into:
    # - 500 original-derived shares (acquired 2022-01-10 -> LTCG): (250 - 20) * 500 = 115,000
    # - 500 bonus-derived shares (acquired 2023-01-10 -> STCG):    (250 - 0) * 500  = 125,000
    await record_transaction(
        ledger_db,
        {
            "ticker": "JIOFIN.NS",
            "txn_type": "SELL",
            "trade_date": "2023-09-01",
            "quantity": 1000,
            "price": 250.0,
            "currency": "INR",
        },
    )
    tax_rep = await generate_indian_tax_report(ledger_db, "default", financial_year="FY2023-24")
    assert tax_rep["summary"]["ltcg_net"] == pytest.approx((250.0 - 20.0) * 500.0)
    assert tax_rep["summary"]["stcg_net"] == pytest.approx((250.0 - 0.0) * 500.0)


# ---------------------------------------------------------------------------
# 6. Indian Tax Schedule: STCG vs LTCG, 31-Jan-2018 Grandfathering & Rs 1.25L Exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_indian_tax_report_stcg_ltcg_grandfathering_and_exemption(ledger_db: AsyncSession):
    # Lot A: Acquired before 31-Jan-2018 (100 shares @ 500 on 2016-05-01)
    # Sold in FY2024-25 @ 2800 -> FMV on 31-Jan-2018 = 960 -> deemed cost = 960
    # Grandfathered LTCG = (2800 - 960) * 100 = 184,000
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2016-05-01",
            "quantity": 100,
            "price": 500.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2024-08-15",
            "quantity": 100,
            "price": 2800.0,
            "currency": "INR",
        },
    )

    # Lot B: Acquired 2024-04-10, Sold 2024-10-10 (< 365 days -> STCG)
    # 50 shares @ 1000 -> sold @ 1400 -> STCG = 20,000
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "BUY",
            "trade_date": "2024-04-10",
            "quantity": 50,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "SELL",
            "trade_date": "2024-10-10",
            "quantity": 50,
            "price": 1400.0,
            "currency": "INR",
        },
    )

    # Lot C: Acquired pre-2018 @ 1000, FMV = 1200, Sold @ 900 (loss -> grandfathering must NOT inflate loss!)
    await record_transaction(
        ledger_db,
        {
            "ticker": "INFY.NS",
            "txn_type": "BUY",
            "trade_date": "2017-01-15",
            "quantity": 10,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "INFY.NS",
            "txn_type": "SELL",
            "trade_date": "2024-11-20",
            "quantity": 10,
            "price": 900.0,
            "currency": "INR",
        },
    )

    report = await generate_indian_tax_report(
        ledger_db,
        portfolio_id="default",
        financial_year="FY2024-25",
        grandfathering_fmv={"RELIANCE.NS": 960.0, "INFY.NS": 1200.0},
    )
    summary = report["summary"]

    # Net LTCG = 184,000 (RELIANCE grandfathered) + (-1,000) (INFY actual cost 1000) = 183,000
    assert summary["ltcg_net"] == pytest.approx(183_000.0)
    assert summary["stcg_net"] == pytest.approx(20_000.0)
    assert summary["ltcg_exemption_used"] == pytest.approx(125_000.0)
    assert summary["taxable_ltcg"] == pytest.approx(58_000.0)
    assert summary["taxable_stcg"] == pytest.approx(20_000.0)
    assert summary["grandfathered_disposals_count"] == 1
    assert summary["estimated_ltcg_tax"] == pytest.approx(58_000.0 * 0.125)
    assert summary["estimated_stcg_tax"] == pytest.approx(20_000.0 * 0.20)


# ---------------------------------------------------------------------------
# 7. Local CSV Tradebook Importers (Zerodha, Groww, Generic) & FastAPI Routes
# ---------------------------------------------------------------------------


ZERODHA_CSV = """symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time
RELIANCE,INE002A01018,2024-01-15,NSE,EQ,EQ,buy,false,10,2750.50,T1001,O1001,2024-01-15T10:05:00
RELIANCE,INE002A01018,2024-01-15,NSE,EQ,EQ,buy,false,10,2750.50,T1001,O1001,2024-01-15T10:05:00
TCS,INE467B01029,2024-02-01,BSE,EQ,A,buy,false,5,3900.00,T1002,O1002,2024-02-01T11:10:00
RELIANCE,INE002A01018,2024-06-10,NSE,EQ,EQ,sell,false,4,2950.00,T1003,O1003,2024-06-10T14:20:00
"""

GROWW_CSV = """Stock name,Symbol,ISIN,Type,Quantity,Value,Exchange,Exchange Order Id,Execution date and time,Order status
HDFC Bank,HDFCBANK,INE040A01034,SELL,5,8500.00,NSE,GRW202,20-07-2024 02:30 PM,Executed
HDFC Bank,HDFCBANK,INE040A01034,BUY,10,15000.00,NSE,GRW201,10-01-2024 10:15 AM,Executed
HDFC Bank,HDFCBANK,INE040A01034,BUY,10,15000.00,NSE,GRW203,11-01-2024 10:15 AM,Cancelled
"""

GENERIC_CSV = """date,ticker,side,quantity,price,fees,currency
2024-03-01,INFY,BUY,20,1500.0,15.0,INR
2024-03-05,AAPL,BUY,5,175.0,1.0,USD
2024-03-06,BADTICK,BUY,-5,100.0,0.0,INR
2024-03-07,NANTICK,BUY,5,nan,0.0,INR
"""


def test_csv_format_auto_detection_and_parsing():
    z = parse_tradebook_csv(ZERODHA_CSV)
    assert z["format"] == "zerodha"
    assert z["parsed_count"] == 3
    assert z["skipped_duplicates"] == 1
    assert z["rows"][0]["ticker"] == "RELIANCE.NS"
    assert z["rows"][1]["ticker"] == "TCS.BO"

    g = parse_tradebook_csv(GROWW_CSV)
    assert g["format"] == "groww"
    assert g["parsed_count"] == 2
    assert g["skipped_non_executed"] == 1
    # Chronologically sorted: BUY before SELL even though SELL appeared first in CSV!
    assert g["rows"][0]["txn_type"] == "BUY"
    assert g["rows"][0]["ticker"] == "HDFCBANK.NS"
    assert g["rows"][0]["price"] == pytest.approx(1500.0)
    assert g["rows"][1]["txn_type"] == "SELL"
    assert g["rows"][1]["price"] == pytest.approx(1700.0)

    gen = parse_tradebook_csv(GENERIC_CSV)
    assert gen["format"] == "generic"
    assert gen["parsed_count"] == 2
    assert len(gen["errors"]) == 2
    assert gen["rows"][0]["ticker"] == "INFY.NS"
    assert gen["rows"][1]["ticker"] == "AAPL"
    assert gen["rows"][1]["currency"] == "USD"

    with pytest.raises(TradebookImportError):
        detect_csv_format(["foo", "bar", "baz"])


@pytest.mark.asyncio
async def test_ledger_api_import_csv_corporate_action_and_tax_report(api_client: AsyncClient):
    # 1) Import Zerodha CSV via JSON body
    r1 = await api_client.post(
        "/api/v1/portfolio/portfolios/p1/import-csv",
        json={"csv_content": ZERODHA_CSV},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["format"] == "zerodha"
    assert d1["imported_count"] == 3
    assert d1["skipped_duplicates"] == 1

    # Re-importing exact same CSV skips all rows as duplicates
    r1_dup = await api_client.post(
        "/api/v1/portfolio/portfolios/p1/import-csv",
        json={"csv_content": ZERODHA_CSV},
    )
    assert r1_dup.status_code == 200
    assert r1_dup.json()["imported_count"] == 0
    assert r1_dup.json()["skipped_duplicates"] == 4

    # 2) Import Groww CSV via multipart file upload
    r2 = await api_client.post(
        "/api/v1/portfolio/portfolios/p1/import-csv",
        files={"file": ("groww_trades.csv", GROWW_CSV.encode("utf-8"), "text/csv")},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["format"] == "groww"
    assert d2["imported_count"] == 2
    assert d2["skipped_non_executed"] == 1

    # 3) Import Generic CSV via raw text/csv
    r3 = await api_client.post(
        "/api/v1/portfolio/portfolios/p1/import-csv",
        content=GENERIC_CSV.encode("utf-8"),
        headers={"content-type": "text/csv"},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["format"] == "generic"
    assert d3["imported_count"] == 2
    assert d3["error_count"] == 2

    # 4) Apply corporate action (2:1 SPLIT on INFY.NS) via API
    r_ca = await api_client.post(
        "/api/v1/portfolio/portfolios/p1/corporate-action",
        json={
            "ticker": "INFY.NS",
            "action_type": "SPLIT",
            "ratio": 2.0,
            "effective_date": "2024-04-01",
        },
    )
    assert r_ca.status_code == 201
    assert r_ca.json()["lots"][0]["remaining_quantity"] == pytest.approx(40.0)
    assert r_ca.json()["lots"][0]["unit_cost"] == pytest.approx(750.0)

    # 5) Fetch Indian tax report via API
    r_tax = await api_client.get(
        "/api/v1/portfolio/portfolios/p1/tax-report",
        params={"financial_year": "FY2024-25", "grandfathering_fmv": json.dumps({"RELIANCE.NS": 960.0})},
    )
    assert r_tax.status_code == 200
    tax_data = r_tax.json()
    assert tax_data["financial_year"] == "FY2024-25"
    # Disposals in FY2024-25: RELIANCE 4*(2950 - 2750.5) = 798, HDFCBANK 5*(1700 - 1500) = 1000 -> total STCG = 1798
    assert tax_data["summary"]["stcg_net"] == pytest.approx(1798.0, abs=1e-4)
    assert tax_data["summary"]["total_disposals"] == 2
