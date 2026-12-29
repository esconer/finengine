"""Regression tests for formal-verification bugs A, B, and C in backend services.

- Bug A: ``cas_importer._cas_dedup_signature`` must include normalized ``folio`` so
  identical same-day SIPs in different folios are not dropped as duplicates.
- Bug B: ``generate_indian_tax_report`` and ``compute_dividend_tds_summary`` must
  scope queries by ``portfolio_id`` and never leak rows from another portfolio.
- Bug C: ``family_portfolio_service.build_family_consolidated_view`` must compute
  ``known_unit_price`` deterministically and invariantly to portfolio ID order.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import AsyncGenerator, Sequence

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.ledger import PortfolioTransaction
from app.services.cas_importer import import_cas_pdf
from app.services.family_portfolio_service import (
    add_family_position,
    build_family_consolidated_view,
    create_family_portfolio,
)
from app.services.ledger_service import generate_indian_tax_report, record_transaction
from app.services.tax_report_service import compute_dividend_tds_summary


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_text_pdf_bytes(lines: Sequence[str]) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )

    ops = ["BT", "/F1 10 Tf", "36 756 Td", "14 TL"]
    for idx, line in enumerate(lines):
        escaped = _escape_pdf_text(line)
        ops.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
    ops.append("ET")

    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest_asyncio.fixture
async def ledger_db() -> AsyncGenerator[AsyncSession, None]:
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


async def _make_temp_async_session(tmp_path: Path, name: str):
    db_file = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_factory


@pytest.mark.asyncio
async def test_bug_a_cas_dedup_distinguishes_different_folios(ledger_db: AsyncSession):
    lines = [
        "CAMS Consolidated Account Statement",
        "Folio No: F1",
        "Sample Equity Fund - Direct Growth - ISIN: INF123K01AA1",
        "10-Jan-2025 SIP Purchase 1,000.00 10.000 100.00 10.000",
        "Folio No: F2",
        "Sample Equity Fund - Direct Growth - ISIN: INF123K01AA1",
        "10-Jan-2025 SIP Purchase 1,000.00 10.000 100.00 10.000",
    ]
    pdf_bytes = _make_text_pdf_bytes(lines)

    first = await import_cas_pdf(ledger_db, portfolio_id="default", pdf_bytes=pdf_bytes)
    assert first["transactions_parsed"] == 2
    assert first["transactions_imported"] == 2
    assert first["duplicates_skipped"] == 0

    rows = (await ledger_db.execute(select(PortfolioTransaction))).scalars().all()
    assert len(rows) == 2

    # Re-importing the exact same PDF must skip both folios as duplicates
    second = await import_cas_pdf(ledger_db, portfolio_id="default", pdf_bytes=pdf_bytes)
    assert second["transactions_parsed"] == 2
    assert second["transactions_imported"] == 0
    assert second["duplicates_skipped"] == 2


@pytest.mark.asyncio
async def test_bug_b_tax_report_and_tds_summary_scoped_by_portfolio_id(ledger_db: AsyncSession):
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-10",
            "quantity": 10,
            "price": 3000.0,
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "SELL",
            "trade_date": "2025-06-15",
            "quantity": 10,
            "price": 3100.0,
        },
    )
    await record_transaction(
        ledger_db,
        {
            "ticker": "TCS.NS",
            "txn_type": "DIVIDEND",
            "trade_date": "2025-07-01",
            "quantity": 100,
            "price": 60.0,
        },
    )

    # Default / portfolio 1 sees TCS.NS when no FamilyPortfolio rows exist
    rep_1 = await generate_indian_tax_report(ledger_db, portfolio_id="1", financial_year="2025-26")
    assert rep_1["summary"]["ltcg_gross"] == pytest.approx(1000.0)
    tds_1 = await compute_dividend_tds_summary(ledger_db, portfolio_id=1, fy="2025-26")
    assert tds_1["total_dividend_inr"] == pytest.approx(6000.0)

    # Non-default portfolio 2 does not exist -> must not leak TCS.NS from default/portfolio 1
    rep_2 = await generate_indian_tax_report(ledger_db, portfolio_id="2", financial_year="2025-26")
    assert rep_2["summary"]["ltcg_gross"] == pytest.approx(0.0)
    assert rep_2["disposals"] == []

    tds_2 = await compute_dividend_tds_summary(ledger_db, portfolio_id=2, fy="2025-26")
    assert tds_2["total_dividend_inr"] == pytest.approx(0.0)
    assert tds_2["companies"] == []

    # When FamilyPortfolio rows exist, scope strictly to each portfolio's tickers
    pf_1 = await create_family_portfolio(ledger_db, "Primary")
    pf_2 = await create_family_portfolio(ledger_db, "Spouse")
    await add_family_position(ledger_db, pf_1.id, "TCS.NS", 10, buy_price=3000.0, last_price=3100.0)
    await add_family_position(ledger_db, pf_2.id, "INFY.NS", 5, buy_price=1500.0, last_price=1600.0)
    await ledger_db.commit()

    rep_pf2 = await generate_indian_tax_report(
        ledger_db, portfolio_id=str(pf_2.id), financial_year="2025-26"
    )
    assert rep_pf2["summary"]["ltcg_gross"] == pytest.approx(0.0)
    assert rep_pf2["disposals"] == []

    tds_pf2 = await compute_dividend_tds_summary(ledger_db, portfolio_id=pf_2.id, fy="2025-26")
    assert tds_pf2["total_dividend_inr"] == pytest.approx(0.0)
    assert tds_pf2["companies"] == []

    rep_pf1 = await generate_indian_tax_report(
        ledger_db, portfolio_id=str(pf_1.id), financial_year="2025-26"
    )
    assert rep_pf1["summary"]["ltcg_gross"] == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_bug_c_family_known_unit_price_order_invariant(tmp_path: Path):
    # Order 1: PF_A (10@100), PF_B (10@200), PF_C (10@None)
    eng1, sf1 = await _make_temp_async_session(tmp_path, "order1.db")
    try:
        async with sf1() as db:
            pf_a = await create_family_portfolio(db, "PF_A")
            pf_b = await create_family_portfolio(db, "PF_B")
            pf_c = await create_family_portfolio(db, "PF_C")
            await add_family_position(db, pf_a.id, "INFY.NS", 10, buy_price=None, last_price=100.0)
            await add_family_position(db, pf_b.id, "INFY.NS", 10, buy_price=None, last_price=200.0)
            await add_family_position(db, pf_c.id, "INFY.NS", 10, buy_price=None, last_price=None)
            await db.commit()
            view1 = await build_family_consolidated_view(db)
    finally:
        await eng1.dispose()

    # Order 2: PF_B (10@200), PF_A (10@100), PF_C (10@None)
    eng2, sf2 = await _make_temp_async_session(tmp_path, "order2.db")
    try:
        async with sf2() as db:
            pf_b = await create_family_portfolio(db, "PF_B")
            pf_a = await create_family_portfolio(db, "PF_A")
            pf_c = await create_family_portfolio(db, "PF_C")
            await add_family_position(db, pf_b.id, "INFY.NS", 10, buy_price=None, last_price=200.0)
            await add_family_position(db, pf_a.id, "INFY.NS", 10, buy_price=None, last_price=100.0)
            await add_family_position(db, pf_c.id, "INFY.NS", 10, buy_price=None, last_price=None)
            await db.commit()
            view2 = await build_family_consolidated_view(db)
    finally:
        await eng2.dispose()

    # VWAP of priced legs = (10*100 + 10*200) / (10 + 10) = 150.0
    # Total MV = 1000 + 2000 + 1500 = 4500.0 regardless of portfolio insertion order
    assert view1["total_market_value"] == pytest.approx(4500.0)
    assert view2["total_market_value"] == pytest.approx(4500.0)
    assert view1["total_market_value"] == view2["total_market_value"]
