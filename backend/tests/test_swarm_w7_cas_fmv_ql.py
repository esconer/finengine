"""
Wave 7 tests for W7-CAS-FMV-QL:
1. Local-first CAS PDF Importer (CAMS/KFintech/NSDL, encrypted & unencrypted, dry-run/import/dedup).
2. Auto-wired Section 112A Jan 31, 2018 FMV grandfathering from bfinance LakeClient.
3. Auto-wired QuantLib option pricing with FBIL yield curve interpolation, discrete dividends, and IV surface.
"""

from __future__ import annotations

from datetime import date, timedelta
import io
from pathlib import Path
from typing import AsyncGenerator, Sequence

from bfinance.lake.client import LakeClient
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pandas as pd
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.derivatives import router as derivatives_router
from app.api.ledger import router as ledger_router
from app.db.database import Base, get_db_session
from app.models.ledger import PortfolioTransaction
from app.services.cas_importer import parse_cas_pdf_bytes
from app.services.derivatives_service import (
    price_quantlib_option,
    resolve_lake_dividend_schedule,
    resolve_lake_iv_surface,
    resolve_lake_risk_free_rate,
)
from app.services.ledger_service import (
    _resolve_lake_fmv_2018,
    generate_indian_tax_report,
    record_transaction,
)


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_text_pdf_bytes(lines: Sequence[str], *, password: str | None = None) -> bytes:
    """Programmatically build a real PDF with extractable text lines using pypdf only."""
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
    resources = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        }
    )
    page[NameObject("/Resources")] = resources

    ops = ["BT", "/F1 10 Tf", "36 756 Td", "14 TL"]
    for idx, line in enumerate(lines):
        escaped = _escape_pdf_text(line)
        if idx == 0:
            ops.append(f"({escaped}) Tj")
        else:
            ops.append(f"T* ({escaped}) Tj")
    ops.append("ET")

    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)

    if password is not None:
        writer.encrypt(user_password=password, owner_password=password)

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


@pytest_asyncio.fixture
async def api_client(ledger_db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    app = FastAPI()
    app.include_router(ledger_router, prefix="/api/v1/portfolio")
    app.include_router(derivatives_router, prefix="/api/v1/derivatives")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield ledger_db

    app.dependency_overrides[get_db_session] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ---------------------------------------------------------------------------
# 1. Local CAS PDF Importer Tests
# ---------------------------------------------------------------------------


def test_parse_unencrypted_cams_cas_pdf():
    lines = [
        "CAMS + KFintech Consolidated Account Statement",
        "Folio No: 12345678/90",
        "HDFC Flexi Cap Fund - Direct Plan - Growth - ISIN: INF179K01UT0",
        "15-Jan-2024 Systematic Investment 10,000.00 100.000 100.00 100.000",
        "15-Feb-2024 SIP Purchase 10,500.00 100.000 105.00 200.000",
        "20-Mar-2024 Redemption (5,500.00) (50.000) 110.00 150.000",
        "Closing Unit Balance: 150.000 NAV on 31-Mar-2024: INR 112.50",
    ]
    pdf_bytes = _make_text_pdf_bytes(lines)
    parsed = parse_cas_pdf_bytes(pdf_bytes)

    assert parsed["provider"] == "CAMS_KFINTECH"
    assert parsed["folios_parsed"] == 1
    assert len(parsed["transactions"]) == 3

    t0, t1, t2 = parsed["transactions"]
    assert t0["txn_type"] == "BUY"
    assert t0["date"] == "2024-01-15"
    assert t0["isin"] == "INF179K01UT0"
    assert t0["symbol"] == "INF179K01UT0"
    assert t0["quantity"] == pytest.approx(100.0)
    assert t0["price"] == pytest.approx(100.0)

    assert t1["txn_type"] == "BUY"
    assert t1["date"] == "2024-02-15"
    assert t1["quantity"] == pytest.approx(100.0)
    assert t1["price"] == pytest.approx(105.0)

    assert t2["txn_type"] == "SELL"
    assert t2["date"] == "2024-03-20"
    assert t2["quantity"] == pytest.approx(50.0)
    assert t2["price"] == pytest.approx(110.0)

    assert len(parsed["holdings_summary"]) == 1
    h = parsed["holdings_summary"][0]
    assert h["isin"] == "INF179K01UT0"
    assert h["units"] == pytest.approx(150.0)
    assert h["last_nav"] == pytest.approx(112.5)
    assert h["market_value"] == pytest.approx(16875.0)


def test_parse_encrypted_nsdl_cas_pdf_and_password_privacy():
    lines = [
        "NSDL Consolidated Account Statement",
        "Folio No: NSDL-998877",
        "Parag Parikh Flexi Cap Fund Direct Growth ISIN: INF879O01027",
        "05/04/2024 Purchase 25,000.00 312.500 80.00 312.500",
        "10/05/2024 Switch Out (8,500.00) (100.000) 85.00 212.500",
    ]
    secret_pw = "PAN1234X-SECRET"
    wrong_pw = "WRONG-PW-SHOULD-NOT-LEAK"
    enc_bytes = _make_text_pdf_bytes(lines, password=secret_pw)

    with pytest.raises(ValueError, match="password-protected"):
        parse_cas_pdf_bytes(enc_bytes)

    with pytest.raises(ValueError, match="Invalid CAS PDF password") as exc_info:
        parse_cas_pdf_bytes(enc_bytes, password=wrong_pw)
    assert wrong_pw not in str(exc_info.value)
    assert secret_pw not in str(exc_info.value)

    parsed = parse_cas_pdf_bytes(enc_bytes, password=secret_pw)
    assert parsed["provider"] == "NSDL_CAS"
    assert parsed["folios_parsed"] == 1
    assert len(parsed["transactions"]) == 2
    assert parsed["transactions"][0]["txn_type"] == "BUY"
    assert parsed["transactions"][1]["txn_type"] == "SELL"


@pytest.mark.asyncio
async def test_import_cas_api_dry_run_import_and_dedup(
    api_client: AsyncClient, ledger_db: AsyncSession
):
    lines = [
        "CAMS Consolidated Account Statement",
        "Folio No: 55443322",
        "SBI Nifty 50 Index Fund Direct Growth - ISIN: INF200K01QX4",
        "01-Jan-2024 Purchase 20,000.00 100.000 200.00 100.000",
        "01-Feb-2024 SIP 10,500.00 50.000 210.00 150.000",
        "01-Mar-2024 Redemption (6,600.00) (30.000) 220.00 120.000",
    ]
    pw = "MYCASPASS"
    pdf_bytes = _make_text_pdf_bytes(lines, password=pw)

    # 1. Wrong password -> 400 without leaking password
    bad_resp = await api_client.post(
        "/api/v1/portfolio/portfolios/default/import-cas",
        files={"file": ("cas.pdf", pdf_bytes, "application/pdf")},
        data={"password": "BAD-PASSWORD-XYZ", "dry_run": "true"},
    )
    assert bad_resp.status_code == 400
    assert "BAD-PASSWORD-XYZ" not in bad_resp.text

    # 2. Dry-run preview -> 200, 0 imported, DB untouched
    preview_resp = await api_client.post(
        "/api/v1/portfolio/portfolios/default/import-cas",
        files={"file": ("cas.pdf", pdf_bytes, "application/pdf")},
        data={"password": pw, "dry_run": "true"},
    )
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["status"] == "preview"
    assert preview["dry_run"] is True
    assert preview["provider"] == "CAMS_KFINTECH"
    assert preview["folios_parsed"] == 1
    assert preview["transactions_parsed"] == 3
    assert preview["transactions_imported"] == 0
    assert preview["duplicates_skipped"] == 0

    rows_after_preview = (await ledger_db.execute(select(PortfolioTransaction))).scalars().all()
    assert len(rows_after_preview) == 0

    # 3. Actual import -> 3 imported
    imp_resp = await api_client.post(
        "/api/v1/portfolio/portfolios/default/import-cas",
        files={"file": ("cas.pdf", pdf_bytes, "application/pdf")},
        data={"password": pw, "dry_run": "false"},
    )
    assert imp_resp.status_code == 200
    imp = imp_resp.json()
    assert imp["status"] == "imported"
    assert imp["dry_run"] is False
    assert imp["transactions_parsed"] == 3
    assert imp["transactions_imported"] == 3
    assert imp["duplicates_skipped"] == 0

    rows_after_imp = (await ledger_db.execute(select(PortfolioTransaction))).scalars().all()
    assert len(rows_after_imp) == 3

    # 4. Re-import same PDF -> all 3 skipped as duplicates
    dup_resp = await api_client.post(
        "/api/v1/portfolio/portfolios/default/import-cas",
        files={"file": ("cas.pdf", pdf_bytes, "application/pdf")},
        data={"password": pw, "dry_run": "false"},
    )
    assert dup_resp.status_code == 200
    dup = dup_resp.json()
    assert dup["transactions_parsed"] == 3
    assert dup["transactions_imported"] == 0
    assert dup["duplicates_skipped"] == 3


# ---------------------------------------------------------------------------
# 2. Auto-Wired Section 112A 2018 FMV Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sec112a_lake_fmv_auto_wired_all_three_statutory_cases(
    ledger_db: AsyncSession, tmp_path: Path
):
    ref_dir = tmp_path / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {"nse_symbol": "RELIANCE", "isin": "INE002A01018", "fmv_inr": 960.0},
            {"nse_symbol": "TCS", "isin": "INE467B01029", "fmv_inr": 1550.0},
            {"nse_symbol": "INFY", "isin": "INE009A01021", "fmv_inr": 575.0},
        ]
    ).to_parquet(ref_dir / "sec112a_fmv_2018.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path)

    # Direct helper checks
    assert _resolve_lake_fmv_2018("RELIANCE.NS", lake=lake) == pytest.approx(960.0)
    assert _resolve_lake_fmv_2018("INE467B01029", lake=lake) == pytest.approx(1550.0)
    assert _resolve_lake_fmv_2018("NONEXISTENT.NS", lake=lake) is None

    # Case 1: sale (1400) > fmv (960) > cost (600) -> deemed_cost = 960, gain = 440 * 10 = 4400
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "BUY", "trade_date": "2017-06-01", "quantity": 10, "price": 600.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "RELIANCE.NS", "txn_type": "SELL", "trade_date": "2024-06-15", "quantity": 10, "price": 1400.0},
    )

    # Case 2: fmv (1550) > sale (1300) > cost (1000) -> deemed_cost = 1300, gain = 0
    await record_transaction(
        ledger_db,
        {"ticker": "TCS.NS", "txn_type": "BUY", "trade_date": "2017-07-01", "quantity": 10, "price": 1000.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "TCS.NS", "txn_type": "SELL", "trade_date": "2024-07-15", "quantity": 10, "price": 1300.0},
    )

    # Case 3: sale (420) < cost (500) < fmv (575) -> deemed_cost = 500, loss = -80 * 10 = -800
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "BUY", "trade_date": "2017-08-01", "quantity": 10, "price": 500.0},
    )
    await record_transaction(
        ledger_db,
        {"ticker": "INFY.NS", "txn_type": "SELL", "trade_date": "2024-08-15", "quantity": 10, "price": 420.0},
    )

    # Auto-wired report (no manual grandfathering_fmv passed!)
    report = await generate_indian_tax_report(
        ledger_db,
        portfolio_id="default",
        financial_year="FY2024-25",
        lake=lake,
    )
    by_ticker = {d["ticker"]: d for d in report["disposals"]}

    d_rel = by_ticker["RELIANCE.NS"]
    assert d_rel["grandfathered"] is True
    assert d_rel["grandfathering_fmv_unit"] == pytest.approx(960.0)
    assert d_rel["grandfathering_fmv_source"] == "lake_sec112a_2018"
    assert d_rel["deemed_cost_unit"] == pytest.approx(960.0)
    assert d_rel["realized_pnl_gross"] == pytest.approx(4400.0)

    d_tcs = by_ticker["TCS.NS"]
    assert d_tcs["grandfathered"] is True
    assert d_tcs["grandfathering_fmv_unit"] == pytest.approx(1550.0)
    assert d_tcs["grandfathering_fmv_source"] == "lake_sec112a_2018"
    assert d_tcs["deemed_cost_unit"] == pytest.approx(1300.0)
    assert d_tcs["realized_pnl_gross"] == pytest.approx(0.0)

    d_infy = by_ticker["INFY.NS"]
    assert d_infy["grandfathered"] is False
    assert d_infy["grandfathering_fmv_unit"] == pytest.approx(575.0)
    assert d_infy["deemed_cost_unit"] == pytest.approx(500.0)
    assert d_infy["realized_pnl_gross"] == pytest.approx(-800.0)

    # Manual override still takes precedence over Lake FMV
    manual_report = await generate_indian_tax_report(
        ledger_db,
        portfolio_id="default",
        financial_year="FY2024-25",
        grandfathering_fmv={"RELIANCE.NS": 1000.0},
        lake=lake,
    )
    rel_manual = next(d for d in manual_report["disposals"] if d["ticker"] == "RELIANCE.NS")
    assert rel_manual["grandfathering_fmv_source"] == "manual"
    assert rel_manual["deemed_cost_unit"] == pytest.approx(1000.0)
    assert rel_manual["realized_pnl_gross"] == pytest.approx(4000.0)


# ---------------------------------------------------------------------------
# 3. Auto-Wired QuantLib & Derivatives Lake Enrichment Tests
# ---------------------------------------------------------------------------


def _build_temp_derivatives_lake(tmp_path: Path, ref_date: date) -> LakeClient:
    macro_dir = tmp_path / "macro"
    macro_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {"date": ref_date.isoformat(), "tenor": "3M", "tenor_years": 0.25, "yield_pct": 6.50},
            {"date": ref_date.isoformat(), "tenor": "1Y", "tenor_years": 1.00, "yield_pct": 6.80},
            {"date": ref_date.isoformat(), "tenor": "5Y", "tenor_years": 5.00, "yield_pct": 7.20},
        ]
    ).to_parquet(macro_dir / "sovereign_yield_curve.parquet", index=False)

    deriv_dir = tmp_path / "derivatives"
    deriv_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {"date": ref_date.isoformat(), "underlying": "RELIANCE", "dte_days": 30, "atm_iv": 0.215},
            {"date": ref_date.isoformat(), "underlying": "RELIANCE", "dte_days": 180, "atm_iv": 0.245},
        ]
    ).to_parquet(deriv_dir / f"iv_surface_{ref_date.year}.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path)

    # Provide deterministic dividend_schedule on this LakeClient instance
    ex_date_1 = ref_date + timedelta(days=90)
    lake.dividend_schedule = lambda query, *, start=None, end=None, exchange="nse": [  # type: ignore[method-assign]
        (ex_date_1, 15.0)
    ] if str(query).upper().startswith("RELIANCE") else []
    return lake


def test_derivatives_lake_helpers_and_quantlib_auto_wiring(tmp_path: Path):
    ref_date = date(2026, 1, 15)
    lake = _build_temp_derivatives_lake(tmp_path, ref_date)

    # 1. FBIL yield curve linear interpolation: 0.50 years is 1/3 of way from 0.25 (6.50%) to 1.00 (6.80%) -> 6.60%
    r_mid, src = resolve_lake_risk_free_rate(182.5, lake=lake)
    assert src == "fbil_yield_curve_lake"
    assert r_mid == pytest.approx(0.066, abs=1e-6)

    # Clamping at short end
    r_short, src_short = resolve_lake_risk_free_rate(15.0, lake=lake)
    assert src_short == "fbil_yield_curve_lake"
    assert r_short == pytest.approx(0.065, abs=1e-6)

    # 2. Dividend schedule helper
    divs = resolve_lake_dividend_schedule("RELIANCE", start=ref_date, end=ref_date + timedelta(days=180), lake=lake)
    assert len(divs) == 1
    assert divs[0] == (ref_date + timedelta(days=90), 15.0)

    # 3. IV surface helper
    surf = resolve_lake_iv_surface("RELIANCE", lake=lake)
    assert len(surf) == 2

    # 4. QuantLib pricing with lake curve + lake dividends + IV surface
    priced = price_quantlib_option(
        spot=2500.0,
        strike=2500.0,
        time_to_expiry=0.5,
        risk_free_rate=None,
        volatility=0.22,
        option_type="CE",
        exercise_style="american",
        symbol="RELIANCE",
        use_lake_curve=True,
        use_lake_dividends=True,
        as_of=ref_date,
        lake=lake,
    )
    assert priced["risk_free_rate"] == pytest.approx(0.066, abs=1e-6)
    enrichment = priced["lake_enrichment"]
    assert enrichment["risk_free_source"] == "fbil_yield_curve_lake"
    assert enrichment["discrete_dividends_count"] == 1
    assert enrichment["iv_surface_atm_iv"] == pytest.approx(0.245, abs=1e-6)

    # Compare against no-dividend American call at same rate: discrete dividend lowers call value
    no_div = price_quantlib_option(
        spot=2500.0,
        strike=2500.0,
        time_to_expiry=0.5,
        risk_free_rate=0.066,
        volatility=0.22,
        option_type="CE",
        exercise_style="american",
    )
    assert priced["price"] < no_div["price"]
    assert no_div["lake_enrichment"]["risk_free_source"] == "explicit"
    assert no_div["lake_enrichment"]["discrete_dividends_count"] == 0


@pytest.mark.asyncio
async def test_derivatives_api_quantlib_lake_enrichment(
    api_client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ref_date = date(2026, 1, 15)
    lake = _build_temp_derivatives_lake(tmp_path, ref_date)
    monkeypatch.setattr("app.services.derivatives_service._get_lake_client", lambda _lake=None: lake)

    resp = await api_client.post(
        "/api/v1/derivatives/price-american",
        json={
            "spot": 2500.0,
            "strike": 2500.0,
            "time_to_expiry": 0.5,
            "risk_free_rate": None,
            "volatility": 0.22,
            "option_type": "CE",
            "exercise_style": "american",
            "symbol": "RELIANCE",
            "use_lake_curve": True,
            "use_lake_dividends": True,
            "as_of": ref_date.isoformat(),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["price"] > 0
    assert body["risk_free_rate"] == pytest.approx(0.066, abs=1e-6)
    assert body["lake_enrichment"]["risk_free_source"] == "fbil_yield_curve_lake"
    assert body["lake_enrichment"]["discrete_dividends_count"] == 1
    assert body["lake_enrichment"]["iv_surface_atm_iv"] == pytest.approx(0.245, abs=1e-6)
