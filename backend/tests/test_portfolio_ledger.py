"""
Comprehensive async SQLite unit & API tests for the FIFO Transaction & Tax-Lot
Ledger + XIRR subsystem.
"""

from __future__ import annotations

from datetime import date
import math
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.ledger import router as ledger_router
from app.db.database import Base, get_db_session
from app.models.database import PortfolioPosition
from app.models.ledger import PortfolioTransaction
from app.services.ledger_service import (
    LedgerNotFoundError,
    LedgerValidationError,
    _xnpv,
    compute_portfolio_xirr,
    delete_transaction,
    get_realized_gains,
    get_tax_lots,
    get_transactions,
    record_transaction,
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
async def ledger_client(ledger_db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """Standalone FastAPI app mounting ledger.router with overridden DB session."""
    app = FastAPI()
    app.include_router(ledger_router, prefix="/api/v1/ledger")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield ledger_db

    app.dependency_overrides[get_db_session] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ---------------------------------------------------------------------------
# 1. FIFO multi-lot consumption & fee allocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fifo_multi_lot_consumption_and_fee_allocation(ledger_db: AsyncSession):
    # Lot 1: Buy 10 @ 100, fees=10, taxes=5 -> unit_cost=100, unit_cost_net=101.5
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2024-01-10",
            "quantity": 10,
            "price": 100.0,
            "fees": 10.0,
            "taxes": 5.0,
            "currency": "INR",
        },
    )
    # Lot 2: Buy 20 @ 120, fees=20, taxes=0 -> unit_cost=120, unit_cost_net=121.0
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2024-02-10",
            "quantity": 20,
            "price": 120.0,
            "fees": 20.0,
            "taxes": 0.0,
            "currency": "INR",
        },
    )
    # Lot 3: Buy 5 @ 150 -> untouched
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2024-03-10",
            "quantity": 5,
            "price": 150.0,
            "currency": "INR",
        },
    )

    # Sell 15 @ 140, fees=15, taxes=15 (total sell cost = 30 -> 2.0 per share)
    sell_res = await record_transaction(
        ledger_db,
        {
            "ticker": "reliance.ns",  # NOCASE / canonical normalization
            "txn_type": "SELL",
            "trade_date": "2024-06-01",
            "quantity": 15,
            "price": 140.0,
            "fees": 15.0,
            "taxes": 15.0,
            "currency": "INR",
        },
    )
    assert sell_res["idempotent_replay"] is False

    # Open lots only (default): Lot 2 (PARTIAL, rem=15) and Lot 3 (OPEN, rem=5)
    open_lots = await get_tax_lots(ledger_db, ticker="RELIANCE.NS", include_closed=False)
    assert len(open_lots) == 2
    assert open_lots[0]["status"] == "PARTIAL"
    assert open_lots[0]["remaining_quantity"] == pytest.approx(15.0)
    assert open_lots[1]["status"] == "OPEN"
    assert open_lots[1]["remaining_quantity"] == pytest.approx(5.0)

    # All lots including closed
    all_lots = await get_tax_lots(ledger_db, ticker="RELIANCE.NS", include_closed=True)
    assert len(all_lots) == 3
    assert all_lots[0]["status"] == "CLOSED"
    assert all_lots[0]["remaining_quantity"] == pytest.approx(0.0)

    # Disposals check: 10 from Lot 1, 5 from Lot 2
    gains = await get_realized_gains(ledger_db, ticker="RELIANCE.NS")
    disposals = gains["disposals"]
    assert len(disposals) == 2

    d1, d2 = disposals[0], disposals[1]
    assert d1["quantity_disposed"] == pytest.approx(10.0)
    assert d1["cost_basis_unit"] == pytest.approx(100.0)
    assert d1["proceeds_unit"] == pytest.approx(140.0)
    assert d1["realized_pnl_gross"] == pytest.approx(400.0)
    # buy_fee_alloc=15.0, sell_fee_alloc=30*(10/15)=20.0 -> total=35.0
    assert d1["allocated_fees"] == pytest.approx(35.0)
    assert d1["realized_pnl_net"] == pytest.approx(365.0)

    assert d2["quantity_disposed"] == pytest.approx(5.0)
    assert d2["cost_basis_unit"] == pytest.approx(120.0)
    assert d2["realized_pnl_gross"] == pytest.approx(100.0)
    # buy_fee_alloc=5*1.0=5.0, sell_fee_alloc=30*(5/15)=10.0 -> total=15.0
    assert d2["allocated_fees"] == pytest.approx(15.0)
    assert d2["realized_pnl_net"] == pytest.approx(85.0)

    assert gains["summary"]["total_realized_pnl_gross"] == pytest.approx(500.0)
    assert gains["summary"]["total_realized_pnl_net"] == pytest.approx(450.0)
    assert gains["summary"]["total_allocated_fees"] == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# 2. STCG vs LTCG classification (exact 365 vs 366 day boundary)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stcg_vs_ltcg_boundary_classification(ledger_db: AsyncSession):
    # Lot 1 acquired 2023-01-01 -> sold 2024-01-02 = 366 days -> LTCG
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "OPENING_BALANCE",
            "trade_date": "2023-01-01",
            "quantity": 10,
            "price": 3000.0,
            "currency": "INR",
        },
    )
    # Lot 2 acquired 2023-01-02 -> sold 2024-01-02 = 365 days -> STCG (<= 365)
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-02",
            "quantity": 10,
            "price": 3200.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "SELL",
            "trade_date": "2024-01-02",
            "quantity": 20,
            "price": 3800.0,
            "currency": "INR",
        },
    )

    gains = await get_realized_gains(ledger_db, ticker="TCS.NS")
    assert len(gains["disposals"]) == 2
    d_ltcg, d_stcg = gains["disposals"]

    assert d_ltcg["holding_period_days"] == 366
    assert d_ltcg["term_class"] == "LTCG"
    assert d_ltcg["realized_pnl_gross"] == pytest.approx(8000.0)

    assert d_stcg["holding_period_days"] == 365
    assert d_stcg["term_class"] == "STCG"
    assert d_stcg["realized_pnl_gross"] == pytest.approx(6000.0)

    summary = gains["summary"]
    assert summary["ltcg_count"] == 1
    assert summary["stcg_count"] == 1
    assert summary["ltcg_net"] == pytest.approx(8000.0)
    assert summary["stcg_net"] == pytest.approx(6000.0)


# ---------------------------------------------------------------------------
# 3. Oversell refusal & atomic rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oversell_refusal_rolls_back_cleanly(ledger_db: AsyncSession):
    await record_transaction(
        ledger_db,
        {
            "ticker": "INFY.NS",
            "txn_type": "BUY",
            "trade_date": "2024-05-01",
            "quantity": 10,
            "price": 1500.0,
            "currency": "INR",
        },
    )

    with pytest.raises(LedgerValidationError, match="Oversell rejected"):
        await record_transaction(
            ledger_db,
            {
                "ticker": "INFY.NS",
                "txn_type": "SELL",
                "trade_date": "2024-05-10",
                "quantity": 12,
                "price": 1600.0,
                "currency": "INR",
            },
        )

    # Ensure rejected SELL was not persisted and lot remains untouched
    txns = await get_transactions(ledger_db, ticker="INFY.NS")
    assert len(txns) == 1
    assert txns[0]["txn_type"] == "BUY"

    lots = await get_tax_lots(ledger_db, ticker="INFY.NS", include_closed=True)
    assert len(lots) == 1
    assert lots[0]["remaining_quantity"] == pytest.approx(10.0)
    assert lots[0]["status"] == "OPEN"


# ---------------------------------------------------------------------------
# 4. Split & Bonus corporate action adjustments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_split_and_bonus_adjust_open_lots_preserving_cost_basis(ledger_db: AsyncSession):
    # Buy 10 @ 1000 with 100 fees -> unit_cost=1000, unit_cost_net=1010, total_cost_net=10100
    await record_transaction(
        ledger_db,
        {
            "ticker": "HDFCBANK.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-10",
            "quantity": 10,
            "price": 1000.0,
            "fees": 100.0,
            "currency": "INR",
        },
    )
    # 2-for-1 split -> 20 shares @ unit_cost=500, unit_cost_net=505
    await record_transaction(
        ledger_db,
        {
            "ticker": "HDFCBANK.NS",
            "txn_type": "SPLIT",
            "trade_date": "2023-06-01",
            "split_ratio": 2.0,
            "currency": "INR",
        },
    )
    lots_after_split = await get_tax_lots(ledger_db, ticker="HDFCBANK.NS")
    assert len(lots_after_split) == 1
    assert lots_after_split[0]["original_quantity"] == pytest.approx(20.0)
    assert lots_after_split[0]["remaining_quantity"] == pytest.approx(20.0)
    assert lots_after_split[0]["unit_cost"] == pytest.approx(500.0)
    assert lots_after_split[0]["unit_cost_net"] == pytest.approx(505.0)

    # 1:1 bonus via quantity=20 on 2023-09-01 (Indian IT Act Sec 55(2)(aa)(iiia) & Sec 2(42A)):
    # Original lot stays 20 @ unit_cost=500, unit_cost_net=505 (acquired 2023-01-10);
    # Bonus shares form a separate zero-cost lot of 20 @ 0.0 acquired 2023-09-01.
    await record_transaction(
        ledger_db,
        {
            "ticker": "HDFCBANK.NS",
            "txn_type": "BONUS",
            "trade_date": "2023-09-01",
            "quantity": 20,
            "currency": "INR",
        },
    )
    lots_after_bonus = await get_tax_lots(ledger_db, ticker="HDFCBANK.NS")
    assert len(lots_after_bonus) == 2
    assert lots_after_bonus[0]["remaining_quantity"] == pytest.approx(20.0)
    assert lots_after_bonus[0]["unit_cost"] == pytest.approx(500.0)
    assert lots_after_bonus[0]["unit_cost_net"] == pytest.approx(505.0)
    assert lots_after_bonus[0]["acquired_date"].startswith("2023-01-10")
    assert lots_after_bonus[1]["remaining_quantity"] == pytest.approx(20.0)
    assert lots_after_bonus[1]["unit_cost"] == pytest.approx(0.0)
    assert lots_after_bonus[1]["unit_cost_net"] == pytest.approx(0.0)
    assert lots_after_bonus[1]["acquired_date"].startswith("2023-09-01")
    # Aggregate cost basis invariant across both lots
    total_cost_net = sum(
        lot["remaining_quantity"] * lot["unit_cost_net"] for lot in lots_after_bonus
    )
    assert total_cost_net == pytest.approx(10100.0)

    # Sell 30 @ 300 on 2024-02-01 (FIFO):
    # - 20 from original lot (2023-01-10 -> 2024-02-01, LTCG): gross = -4000, fees = 100, net = -4100
    # - 10 from zero-cost bonus lot (2023-09-01 -> 2024-02-01, STCG): gross = +3000, fees = 0, net = +3000
    await record_transaction(
        ledger_db,
        {
            "ticker": "HDFCBANK.NS",
            "txn_type": "SELL",
            "trade_date": "2024-02-01",
            "quantity": 30,
            "price": 300.0,
            "currency": "INR",
        },
    )
    lots_after_sell = await get_tax_lots(ledger_db, ticker="HDFCBANK.NS")
    assert len(lots_after_sell) == 1
    assert lots_after_sell[0]["remaining_quantity"] == pytest.approx(10.0)
    assert lots_after_sell[0]["unit_cost"] == pytest.approx(0.0)
    assert lots_after_sell[0]["acquired_date"].startswith("2023-09-01")
    assert lots_after_sell[0]["status"] == "PARTIAL"

    gains = await get_realized_gains(ledger_db, ticker="HDFCBANK.NS")
    assert len(gains["disposals"]) == 2
    d_orig, d_bonus = gains["disposals"]
    assert d_orig["term_class"] == "LTCG"  # 2023-01-10 -> 2024-02-01 (>12m)
    assert d_orig["cost_basis_unit"] == pytest.approx(500.0)
    assert d_orig["realized_pnl_net"] == pytest.approx(-4100.0)
    assert d_bonus["term_class"] == "STCG"  # 2023-09-01 -> 2024-02-01 (<=12m)
    assert d_bonus["cost_basis_unit"] == pytest.approx(0.0)
    assert d_bonus["realized_pnl_net"] == pytest.approx(3000.0)
    assert gains["summary"]["total_realized_pnl_gross"] == pytest.approx(-1000.0)
    assert gains["summary"]["total_realized_pnl_net"] == pytest.approx(-1100.0)
    assert gains["summary"]["ltcg_net"] == pytest.approx(-4100.0)
    assert gains["summary"]["stcg_net"] == pytest.approx(3000.0)


# ---------------------------------------------------------------------------
# 5. Idempotency & deletion replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotency_key_and_delete_replay(ledger_db: AsyncSession):
    payload = {
        "ticker": "AAPL",
        "txn_type": "BUY",
        "trade_date": "2024-01-15",
        "quantity": 10,
        "price": 180.0,
        "currency": "USD",
        "idempotency_key": "broker-order-abc-123",
    }
    first = await record_transaction(ledger_db, payload)
    second = await record_transaction(ledger_db, payload)

    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert first["transaction"]["id"] == second["transaction"]["id"]
    assert len(await get_transactions(ledger_db, ticker="AAPL")) == 1

    # Add a SELL, then delete the SELL -> lot should reopen to 10 OPEN
    sell_res = await record_transaction(
        ledger_db,
        {
            "ticker": "AAPL",
            "txn_type": "SELL",
            "trade_date": "2024-02-15",
            "quantity": 4,
            "price": 190.0,
            "currency": "USD",
        },
    )
    assert sell_res["lots"][0]["remaining_quantity"] == pytest.approx(6.0)

    # Deleting the BUY while SELL exists must fail (oversell) and keep both rows
    with pytest.raises(LedgerValidationError, match="Oversell rejected"):
        await delete_transaction(ledger_db, first["transaction"]["id"])
    assert len(await get_transactions(ledger_db, ticker="AAPL")) == 2

    # Deleting the SELL succeeds and restores the BUY lot to OPEN / 10
    del_res = await delete_transaction(ledger_db, sell_res["transaction"]["id"])
    assert del_res["deleted_id"] == sell_res["transaction"]["id"]
    assert len(del_res["lots"]) == 1
    assert del_res["lots"][0]["remaining_quantity"] == pytest.approx(10.0)
    assert del_res["lots"][0]["status"] == "OPEN"

    with pytest.raises(LedgerNotFoundError):
        await delete_transaction(ledger_db, 999999)


# ---------------------------------------------------------------------------
# 6. Indian FY (April 1 - March 31) realized gains filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_indian_fy_filtering_boundaries(ledger_db: AsyncSession):
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-01",
            "quantity": 100,
            "price": 300.0,
            "currency": "INR",
        },
    )
    # Sale on March 31, 2025 -> belongs to FY2024-25 (April 1 2024 - March 31 2025)
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "SELL",
            "trade_date": "2025-03-31",
            "quantity": 40,
            "price": 400.0,
            "currency": "INR",
        },
    )
    # Sale on April 1, 2025 -> belongs to FY2025-26 (April 1 2025 - March 31 2026)
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "SELL",
            "trade_date": "2025-04-01",
            "quantity": 60,
            "price": 450.0,
            "currency": "INR",
        },
    )

    fy2425 = await get_realized_gains(ledger_db, ticker="ITC.NS", fy="FY2024-25")
    assert fy2425["summary"]["fy"] == "FY2024-25"
    assert fy2425["summary"]["total_count"] == 1
    assert fy2425["summary"]["ltcg_net"] == pytest.approx(4000.0)

    fy2526 = await get_realized_gains(ledger_db, ticker="ITC.NS", fy="2025-26")
    assert fy2526["summary"]["fy"] == "FY2025-26"
    assert fy2526["summary"]["total_count"] == 1
    assert fy2526["summary"]["ltcg_net"] == pytest.approx(9000.0)

    with pytest.raises(LedgerValidationError):
        await get_realized_gains(ledger_db, fy="2024-27")


# ---------------------------------------------------------------------------
# 7. XIRR accuracy (< 1e-10) & strict quant honesty refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xirr_exact_one_year_and_multi_cashflow_accuracy(ledger_db: AsyncSession):
    # Invest 100,000 on 2024-01-01; worth 120,000 exactly 365 days later -> XIRR = 0.20
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2024-01-01",
            "quantity": 100,
            "price": 1000.0,
            "currency": "INR",
        },
    )
    res_1y = await compute_portfolio_xirr(
        ledger_db,
        current_market_value=120_000.0,
        as_of="2024-12-31",  # 2024 is leap year -> 365 days from Jan 1 to Dec 31
    )
    assert res_1y["status"] == "ok"
    assert res_1y["xirr"] == pytest.approx(0.20, abs=1e-10)

    # Add a second SIP buy + dividend + partial sell, verify XNPV(xirr) ~ 0 (< 1e-10 rel)
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2024-07-01",
            "quantity": 50,
            "price": 1100.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "DIVIDEND",
            "trade_date": "2024-09-15",
            "quantity": 150,
            "price": 10.0,
            "currency": "INR",
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2025-01-15",
            "quantity": 30,
            "price": 1250.0,
            "fees": 50.0,
            "currency": "INR",
        },
    )

    res_multi = await compute_portfolio_xirr(
        ledger_db,
        current_market_value=155_000.0,
        as_of="2025-06-30",
    )
    assert res_multi["status"] == "ok"
    r = res_multi["xirr"]
    assert r is not None and math.isfinite(r)

    # Independently verify XNPV(r) == 0 to < 1e-10 relative precision
    d0 = date(2024, 1, 1)
    flows = [
        (0.0, -100_000.0),
        ((date(2024, 7, 1) - d0).days / 365.0, -55_000.0),
        ((date(2024, 9, 15) - d0).days / 365.0, 1_500.0),
        ((date(2025, 1, 15) - d0).days / 365.0, 37_450.0),
        ((date(2025, 6, 30) - d0).days / 365.0, 155_000.0),
    ]
    residual = abs(_xnpv(r, flows))
    assert residual < 1e-10 * sum(abs(cf) for _, cf in flows)


@pytest.mark.asyncio
async def test_xirr_honest_refusal_cases(ledger_db: AsyncSession):
    # 1. Empty ledger -> < 2 distinct dates
    empty = await compute_portfolio_xirr(ledger_db, current_market_value=10_000.0, as_of="2025-01-01")
    assert empty["status"] == "unavailable"
    assert empty["xirr"] is None
    assert "2 distinct" in empty["reason"]

    # 2. Single date (BUY on same date as as_of) -> < 2 distinct dates
    await record_transaction(
        ledger_db,
        {
            "ticker": "MSFT",
            "txn_type": "BUY",
            "trade_date": "2025-01-01",
            "quantity": 10,
            "price": 400.0,
            "currency": "USD",
        },
    )
    same_day = await compute_portfolio_xirr(ledger_db, current_market_value=4_100.0, as_of="2025-01-01")
    assert same_day["status"] == "unavailable"
    assert same_day["xirr"] is None

    # 3. Same-sign cash flows only (two BUYs, zero market value) -> unavailable
    await record_transaction(
        ledger_db,
        {
            "ticker": "MSFT",
            "txn_type": "BUY",
            "trade_date": "2025-03-01",
            "quantity": 5,
            "price": 410.0,
            "currency": "USD",
        },
    )
    same_sign = await compute_portfolio_xirr(ledger_db, current_market_value=0.0, as_of="2025-06-01")
    assert same_sign["status"] == "unavailable"
    assert same_sign["xirr"] is None
    assert "same sign" in same_sign["reason"]

    # 4. Negative / NaN market value -> unavailable
    bad_mv = await compute_portfolio_xirr(ledger_db, current_market_value=-100.0, as_of="2025-06-01")
    assert bad_mv["status"] == "unavailable"
    assert bad_mv["xirr"] is None


# ---------------------------------------------------------------------------
# 8. FastAPI Router integration tests & FK SET NULL invariant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_api_end_to_end(ledger_client: AsyncClient, ledger_db: AsyncSession):
    # Seed a PortfolioPosition to verify optional position_id FK and SET NULL
    pos = PortfolioPosition(
        ticker="NVDA",
        weight=1.0,
        quantity=10.0,
        buy_price=100.0,
        last_price=130.0,
        market_value=1300.0,
    )
    ledger_db.add(pos)
    await ledger_db.commit()
    await ledger_db.refresh(pos)

    # POST /transactions (201)
    r_buy = await ledger_client.post(
        "/api/v1/ledger/transactions",
        json={
            "ticker": "NVDA",
            "position_id": pos.id,
            "txn_type": "BUY",
            "trade_date": "2024-01-01",
            "quantity": 10,
            "price": 100.0,
            "currency": "USD",
            "idempotency_key": "api-buy-nvda-1",
        },
    )
    assert r_buy.status_code == 201
    buy_data = r_buy.json()
    assert buy_data["idempotent_replay"] is False
    buy_id = buy_data["transaction"]["id"]

    # Re-POST same idempotency_key -> 200 idempotent replay
    r_dup = await ledger_client.post(
        "/api/v1/ledger/transactions",
        json={
            "ticker": "NVDA",
            "position_id": pos.id,
            "txn_type": "BUY",
            "trade_date": "2024-01-01",
            "quantity": 10,
            "price": 100.0,
            "currency": "USD",
            "idempotency_key": "api-buy-nvda-1",
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["idempotent_replay"] is True
    assert r_dup.json()["transaction"]["id"] == buy_id

    # Oversell via API -> 400
    r_over = await ledger_client.post(
        "/api/v1/ledger/transactions",
        json={
            "ticker": "NVDA",
            "txn_type": "SELL",
            "trade_date": "2024-06-01",
            "quantity": 50,
            "price": 120.0,
            "currency": "USD",
        },
    )
    assert r_over.status_code == 400
    assert "Oversell" in r_over.json()["detail"]

    # Valid SELL via API -> 201
    r_sell = await ledger_client.post(
        "/api/v1/ledger/transactions",
        json={
            "ticker": "NVDA",
            "txn_type": "SELL",
            "trade_date": "2024-06-01",
            "quantity": 4,
            "price": 125.0,
            "currency": "USD",
        },
    )
    assert r_sell.status_code == 201
    sell_id = r_sell.json()["transaction"]["id"]

    # GET /transactions
    r_list = await ledger_client.get("/api/v1/ledger/transactions", params={"ticker": "NVDA"})
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 2

    # GET /tax-lots
    r_lots = await ledger_client.get("/api/v1/ledger/tax-lots", params={"ticker": "NVDA"})
    assert r_lots.status_code == 200
    assert r_lots.json()["count"] == 1
    assert r_lots.json()["tax_lots"][0]["remaining_quantity"] == pytest.approx(6.0)

    # GET /realized-gains with FY filter
    r_gains = await ledger_client.get(
        "/api/v1/ledger/realized-gains",
        params={"ticker": "NVDA", "fy": "FY2024-25"},
    )
    assert r_gains.status_code == 200
    assert r_gains.json()["summary"]["stcg_net"] == pytest.approx(100.0)

    # GET /xirr using default PortfolioPosition market value (1300.0)
    r_xirr = await ledger_client.get("/api/v1/ledger/xirr", params={"as_of": "2024-12-31"})
    assert r_xirr.status_code == 200
    assert r_xirr.json()["status"] == "ok"
    assert r_xirr.json()["xirr"] > 0.0

    # DELETE /transactions/{sell_id}
    r_del = await ledger_client.delete(f"/api/v1/ledger/transactions/{sell_id}")
    assert r_del.status_code == 200
    assert r_del.json()["lots"][0]["remaining_quantity"] == pytest.approx(10.0)

    # Verify deleting PortfolioPosition sets transaction.position_id to NULL (ON DELETE SET NULL)
    await ledger_db.delete(pos)
    await ledger_db.commit()
    txn_row = (
        await ledger_db.execute(
            select(PortfolioTransaction).where(PortfolioTransaction.id == buy_id)
        )
    ).scalar_one()
    assert txn_row.position_id is None
