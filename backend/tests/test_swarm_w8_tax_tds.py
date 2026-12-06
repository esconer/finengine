"""
Wave 8 tests for W8-FE-TAX-UI backend:
1. ITR-2 Schedule CG & Schedule 112A JSON + RFC-4180 CSV export.
2. All 5 statutory Indian advance-tax buckets for STCG & LTCG.
3. Rs 1,25,000 LTCG exemption, 20% STCG & 12.5% LTCG tax calculation.
4. Section 112A 31-Jan-2018 FMV grandfathering via LakeClient.fmv_2018() + fail-closed honesty when absent.
5. Section 194 Rs 5,000 dividend TDS threshold (both below & above Rs 5,000) & API routes.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import AsyncGenerator

from bfinance.lake.client import LakeClient
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pandas as pd
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.ledger import router as ledger_router
from app.db.database import Base, get_db_session
from app.services.ledger_service import record_transaction
from app.services.tax_report_service import (
    compute_dividend_tds_summary,
    format_schedule_112a_csv,
    generate_itr2_schedule_cg,
)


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


@pytest_asyncio.fixture
async def api_client(ledger_db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    app = FastAPI()
    app.include_router(ledger_router, prefix="/api/v1/portfolio")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield ledger_db

    app.dependency_overrides[get_db_session] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _make_fmv_lake(tmp_path: Path) -> LakeClient:
    ref_dir = tmp_path / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {"nse_symbol": "RELIANCE", "isin": "INE002A01018", "fmv_inr": 960.0},
            {"nse_symbol": "TCS", "isin": "INE467B01029", "fmv_inr": 1550.0},
        ]
    ).to_parquet(ref_dir / "sec112a_fmv_2018.parquet", index=False)
    return LakeClient(lake_dir=tmp_path)


@pytest.mark.asyncio
async def test_itr2_schedule_112a_fmv_exemption_and_five_advance_tax_buckets(
    ledger_db: AsyncSession, tmp_path: Path
):
    lake = _make_fmv_lake(tmp_path)

    # 1. Pre-2018 LTCG lot with Lake FMV 2018 (RELIANCE: cost 600, fmv 960, sale 2560, qty 100)
    #    Deemed cost = 960 -> LTCG = (2560 - 960) * 100 = 160,000 -> bucket: upto_jun15 (2025-05-10)
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "BUY", "trade_date": "2017-06-01", "quantity": 100, "price": 600.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "SELL", "trade_date": "2025-05-10", "quantity": 100, "price": 2560.0},
    )

    # 2. Post-2018 LTCG lot sold in jun16_to_sep15 (2025-07-20): gain = (1400 - 1000) * 100 = 40,000
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "BUY", "trade_date": "2023-01-10", "quantity": 100, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "SELL", "trade_date": "2025-07-20", "quantity": 100, "price": 1400.0},
    )

    # 3. STCG lot sold in sep16_to_dec15 (2025-10-15): gain = (200 - 150) * 100 = 5,000
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "BUY", "trade_date": "2025-06-01", "quantity": 100, "price": 150.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "SELL", "trade_date": "2025-10-15", "quantity": 100, "price": 200.0},
    )

    # 4. STCG lot sold in dec16_to_mar15 (2026-01-20): gain = (550 - 500) * 200 = 10,000
    await record_transaction(
        ledger_db,
        {"ticker": "SBIN.NS", "txn_type": "BUY", "trade_date": "2025-09-01", "quantity": 200, "price": 500.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "SBIN.NS", "txn_type": "SELL", "trade_date": "2026-01-20", "quantity": 200, "price": 550.0},
    )

    # 5. LTCG lot sold in mar16_to_mar31 (2026-03-25): gain = (1200 - 1000) * 50 = 10,000
    await record_transaction(
        ledger_db,
        {"ticker": "HDFCBANK.NS", "txn_type": "BUY", "trade_date": "2024-01-15", "quantity": 50, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "HDFCBANK.NS", "txn_type": "SELL", "trade_date": "2026-03-25", "quantity": 50, "price": 1200.0},
    )

    report = await generate_itr2_schedule_cg(ledger_db, portfolio_id=1, fy="2025-26", lake=lake)

    assert report["fy"] == "2025-26"
    assert report["period_start"] == "2025-04-01"
    assert report["period_end"] == "2026-03-31"
    assert report["portfolio_id"] == 1

    # Totals & exemptions:
    # STCG = 5,000 + 10,000 = 15,000 -> 20% tax = 3,000
    # LTCG = 160,000 + 40,000 + 10,000 = 210,000
    # Exemption = 125,000 -> Taxable LTCG = 85,000 -> 12.5% tax = 10,625
    assert report["stcg_total_inr"] == pytest.approx(15_000.0)
    assert report["ltcg_total_inr"] == pytest.approx(210_000.0)
    assert report["ltcg_exemption_inr"] == pytest.approx(125_000.0)
    assert report["taxable_ltcg_inr"] == pytest.approx(85_000.0)
    assert report["estimated_stcg_tax_inr"] == pytest.approx(3_000.0)
    assert report["estimated_ltcg_tax_inr"] == pytest.approx(10_625.0)

    # All 5 statutory advance-tax buckets populated accurately
    buckets = report["advance_tax_buckets"]
    assert list(buckets.keys()) == [
        "upto_jun15",
        "jun16_to_sep15",
        "sep16_to_dec15",
        "dec16_to_mar15",
        "mar16_to_mar31",
    ]
    assert buckets["upto_jun15"]["ltcg_inr"] == pytest.approx(160_000.0)
    assert buckets["jun16_to_sep15"]["ltcg_inr"] == pytest.approx(40_000.0)
    assert buckets["sep16_to_dec15"]["stcg_inr"] == pytest.approx(5_000.0)
    assert buckets["dec16_to_mar15"]["stcg_inr"] == pytest.approx(10_000.0)
    assert buckets["mar16_to_mar31"]["ltcg_inr"] == pytest.approx(10_000.0)

    # Schedule 112A rows check (3 LTCG disposals)
    rows = report["schedule_112a_rows"]
    assert len(rows) == 3
    rel_row = next(r for r in rows if r["symbol"] == "RELIANCE.NS")
    assert rel_row["isin"] == "INE002A01018"
    assert rel_row["fmv_2018_per_share_inr"] == pytest.approx(960.0)
    assert rel_row["cost_of_acquisition_inr"] == pytest.approx(60_000.0)
    assert rel_row["effective_cost_inr"] == pytest.approx(96_000.0)
    assert rel_row["sale_value_inr"] == pytest.approx(256_000.0)
    assert rel_row["ltcg_inr"] == pytest.approx(160_000.0)

    infy_row = next(r for r in rows if r["symbol"] == "INFY.NS")
    assert infy_row["fmv_2018_per_share_inr"] is None
    assert infy_row["isin"] is None


@pytest.mark.asyncio
async def test_itr2_fail_closed_when_lake_fmv_absent(ledger_db: AsyncSession, tmp_path: Path):
    empty_lake = LakeClient(lake_dir=tmp_path)
    await record_transaction(
        ledger_db,
        {"ticker": "UNKNOWN2017.NS", "txn_type": "BUY", "trade_date": "2017-03-01", "quantity": 10, "price": 100.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "UNKNOWN2017.NS", "txn_type": "SELL", "trade_date": "2025-08-01", "quantity": 10, "price": 300.0},
    )

    report = await generate_itr2_schedule_cg(ledger_db, portfolio_id=1, fy="2025-26", lake=empty_lake)
    assert len(report["schedule_112a_rows"]) == 1
    row = report["schedule_112a_rows"][0]
    assert row["fmv_2018_per_share_inr"] is None
    assert row["effective_cost_inr"] == pytest.approx(1000.0)
    assert row["ltcg_inr"] == pytest.approx(2000.0)
    assert report["taxable_ltcg_inr"] == pytest.approx(0.0)
    assert report["estimated_ltcg_tax_inr"] == pytest.approx(0.0)
    assert any("UNKNOWN2017.NS" in w for w in report["warnings"])


def test_format_schedule_112a_csv_rfc4180_and_formula_injection():
    fake_report = {
        "schedule_112a_rows": [
            {
                "isin": "=CMD|' /C calc'!A0",
                "symbol": "+RELIANCE,NS",
                "quantity": 10,
                "buy_date": "2017-06-01",
                "sell_date": "2025-05-10",
                "sale_value_inr": 25600.0,
                "cost_of_acquisition_inr": 6000.0,
                "fmv_2018_per_share_inr": 960.0,
                "effective_cost_inr": 9600.0,
                "ltcg_inr": -500.25,
            },
            {
                "isin": None,
                "symbol": "@HYPERLINK",
                "quantity": 5,
                "buy_date": "2022-01-01",
                "sell_date": "2025-09-01",
                "sale_value_inr": 5000.0,
                "cost_of_acquisition_inr": 4000.0,
                "fmv_2018_per_share_inr": None,
                "effective_cost_inr": 4000.0,
                "ltcg_inr": 1000.0,
            },
        ]
    }
    csv_text = format_schedule_112a_csv(fake_report)
    assert "\r\n" in csv_text

    parsed = list(csv.reader(io.StringIO(csv_text)))
    assert parsed[0] == [
        "isin",
        "symbol",
        "quantity",
        "buy_date",
        "sell_date",
        "sale_value_inr",
        "cost_of_acquisition_inr",
        "fmv_2018_per_share_inr",
        "effective_cost_inr",
        "ltcg_inr",
    ]
    # Formula triggers escaped with leading single-quote; negative numbers intact
    assert parsed[1][0].startswith("'=")
    assert parsed[1][1] == "'+RELIANCE,NS"
    assert parsed[1][9] == "-500.25"
    assert parsed[2][0] == ""
    assert parsed[2][1] == "'@HYPERLINK"
    assert parsed[2][7] == ""


@pytest.mark.asyncio
async def test_dividend_tds_summary_sec194_threshold_below_and_above(ledger_db: AsyncSession):
    # Company 1: ITC.NS — 2 payouts in FY 2025-26 totaling Rs 12,500 (> Rs 10,000 Finance Act 2025 threshold -> 10% TDS = 1,250)
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "DIVIDEND", "trade_date": "2025-06-10", "quantity": 500, "price": 13.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "ITC.NS", "txn_type": "DIVIDEND", "trade_date": "2026-02-15", "quantity": 500, "price": 12.0},
    )

    # Company 2: INFY.NS — exactly Rs 10,000 (not exceeding Rs 10,000 FY25-26 threshold -> NO TDS)
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "DIVIDEND", "trade_date": "2025-07-01", "quantity": 500, "price": 20.0},
    )

    # Company 3: TCS.NS — Rs 2,400 (< Rs 5,000 -> NO TDS)
    await record_transaction(
        ledger_db,
        {"ticker": "TCS.NS", "txn_type": "DIVIDEND", "trade_date": "2025-11-12", "quantity": 80, "price": 30.0},
    )

    # Prior FY dividend (FY 2024-25) must be excluded from FY 2025-26
    await record_transaction(
        ledger_db,
        {"ticker": "TCS.NS", "txn_type": "DIVIDEND", "trade_date": "2025-03-20", "quantity": 500, "price": 20.0},
    )

    summary = await compute_dividend_tds_summary(ledger_db, portfolio_id=1, fy="2025-26")

    assert summary["fy"] == "2025-26"
    assert summary["period_start"] == "2025-04-01"
    assert summary["period_end"] == "2026-03-31"
    assert summary["threshold_inr"] == pytest.approx(10_000.0)
    assert summary["total_dividend_inr"] == pytest.approx(24_900.0)
    assert summary["total_estimated_tds_inr"] == pytest.approx(1_250.0)

    above = summary["companies_above_5000_threshold"]
    assert len(above) == 1
    assert above[0]["symbol"] == "ITC.NS"
    assert above[0]["tds_applicable"] is True
    assert above[0]["estimated_tds_inr"] == pytest.approx(1_250.0)
    assert above[0]["payout_count"] == 2

    by_sym = {c["symbol"]: c for c in summary["companies"]}
    assert by_sym["INFY.NS"]["total_dividend_inr"] == pytest.approx(10_000.0)
    assert by_sym["INFY.NS"]["tds_applicable"] is False
    assert by_sym["INFY.NS"]["estimated_tds_inr"] == pytest.approx(0.0)

    assert by_sym["TCS.NS"]["total_dividend_inr"] == pytest.approx(2_400.0)
    assert by_sym["TCS.NS"]["tds_applicable"] is False
    assert by_sym["TCS.NS"]["payout_count"] == 1
    assert len(summary["warnings"]) == 1
    assert "ITC.NS" in summary["warnings"][0]


@pytest.mark.asyncio
async def test_itr2_export_and_tds_summary_http_routes(
    api_client: AsyncClient, ledger_db: AsyncSession
):
    await record_transaction(
        ledger_db,
        {"ticker": "WIPRO.NS", "txn_type": "BUY", "trade_date": "2023-05-01", "quantity": 100, "price": 400.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "WIPRO.NS", "txn_type": "SELL", "trade_date": "2025-08-15", "quantity": 100, "price": 600.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "WIPRO.NS", "txn_type": "DIVIDEND", "trade_date": "2025-09-01", "quantity": 1000, "price": 12.0},
    )

    # 1. JSON export route
    json_resp = await api_client.get(
        "/api/v1/portfolio/portfolios/1/tax-report/export",
        params={"fy": "2025-26", "format": "itr2_json"},
    )
    assert json_resp.status_code == 200
    data = json_resp.json()
    assert data["fy"] == "2025-26"
    assert data["ltcg_total_inr"] == pytest.approx(20_000.0)
    assert len(data["schedule_112a_rows"]) == 1

    # 2. CSV export route
    csv_resp = await api_client.get(
        "/api/v1/portfolio/portfolios/1/tax-report/export",
        params={"fy": "2025-26", "format": "itr2_csv"},
    )
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "attachment;" in csv_resp.headers["content-disposition"]
    assert "WIPRO.NS" in csv_resp.text

    # 3. Dividend TDS summary route
    tds_resp = await api_client.get(
        "/api/v1/portfolio/portfolios/1/dividends/tds-summary",
        params={"fy": "2025-26"},
    )
    assert tds_resp.status_code == 200
    tds = tds_resp.json()
    assert tds["threshold_inr"] == pytest.approx(10_000.0)
    assert tds["total_dividend_inr"] == pytest.approx(12_000.0)
    assert len(tds["companies_above_5000_threshold"]) == 1
    assert tds["companies_above_5000_threshold"][0]["estimated_tds_inr"] == pytest.approx(1_200.0)

    # 4. Invalid FY returns 400
    bad_resp = await api_client.get(
        "/api/v1/portfolio/portfolios/1/dividends/tds-summary",
        params={"fy": "not-a-fy"},
    )
    assert bad_resp.status_code == 400


@pytest.mark.asyncio
async def test_itr2_resolves_isin_via_lake_resolve_without_2018_parquet(ledger_db: AsyncSession):
    from types import SimpleNamespace

    class _MockResolveLake:
        lake_dir = None

        def resolve(self, query: str):
            if "ZOMATO" in str(query).upper():
                return SimpleNamespace(isin="INE758T01015")
            return SimpleNamespace(isin=None)

        def fmv_2018(self, _tokens):
            return {}

    await record_transaction(
        ledger_db,
        {"ticker": "ZOMATO.NS", "txn_type": "BUY", "trade_date": "2022-05-01", "quantity": 100, "price": 60.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "ZOMATO.NS", "txn_type": "SELL", "trade_date": "2025-08-15", "quantity": 100, "price": 260.0},
    )

    report = await generate_itr2_schedule_cg(
        ledger_db, portfolio_id=1, fy="2025-26", lake=_MockResolveLake()
    )
    assert len(report["schedule_112a_rows"]) == 1
    assert report["schedule_112a_rows"][0]["isin"] == "INE758T01015"


@pytest.mark.asyncio
async def test_analyze_tax_harvest_scopes_family_portfolio_and_rejects_unknown(ledger_db: AsyncSession):
    from datetime import date
    from app.models.database import PortfolioPosition
    from app.services.family_portfolio_service import add_family_position, create_family_portfolio
    from app.services.ledger_service import LedgerValidationError, analyze_tax_harvest

    # Primary portfolio holds TCS.NS; open lots exist for TCS.NS (10) and RELIANCE.NS (25)
    ledger_db.add(
        PortfolioPosition(
            ticker="TCS.NS",
            weight=1.0,
            quantity=10.0,
            buy_price=3000.0,
            last_price=4000.0,
            market_value=40_000.0,
            sector="IT",
        )
    )
    await ledger_db.commit()

    await record_transaction(
        ledger_db,
        {"ticker": "TCS.NS", "txn_type": "BUY", "trade_date": "2022-01-10", "quantity": 10, "price": 3000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "BUY", "trade_date": "2022-01-10", "quantity": 25, "price": 1500.0},
    )

    # Family portfolio (id > 1) holds only 10 shares of RELIANCE.NS
    await create_family_portfolio(ledger_db, "Self")
    fam = await create_family_portfolio(ledger_db, "Spouse")
    assert fam.id > 1
    await add_family_position(
        ledger_db, fam.id, "RELIANCE.NS", quantity=10.0, buy_price=1500.0, last_price=2800.0, sector="Energy"
    )
    await ledger_db.commit()

    rep = await analyze_tax_harvest(ledger_db, portfolio_id=fam.id, as_of_date=date(2025, 8, 1))
    harvest_tickers = [item["ticker"] for item in rep["ltcg_125k_harvest_plan"]]
    assert harvest_tickers == ["RELIANCE.NS"]
    assert rep["ltcg_125k_harvest_plan"][0]["available_quantity"] == pytest.approx(10.0)

    with pytest.raises(LedgerValidationError, match="Unknown family portfolio_id"):
        await analyze_tax_harvest(ledger_db, portfolio_id=999999, as_of_date=date(2025, 8, 1))
