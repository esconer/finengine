"""Tests for Wave 7 Mutual Fund X-Ray service and API endpoints (W7-MF-XRAY)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from bfinance.lake import LakeClient

from app.db.database import get_db_session
from app.models.database import PortfolioPosition
from app.services import mf_xray_service
from app.services.mf_xray_service import (
    PortfolioNotFoundError,
    compute_portfolio_id_xray,
    compute_portfolio_xray,
)


def _seed_mf_lake(tmp_path: Path) -> LakeClient:
    """Create a real local LakeClient populated with frozen AMFI TER & holdings schemas."""
    mf_dir = tmp_path / "mutual_funds"
    mf_dir.mkdir(parents=True, exist_ok=True)

    # Exact frozen AMFI_TER_MAP_COLS schema (isin_growth, regular_ter_pct, direct_ter_pct, ...)
    ter_df = pd.DataFrame(
        {
            "as_of_date": ["2026-03-31", "2026-03-31", "2026-03-31"],
            "scheme_code": ["119550", "119551", "122639"],
            "scheme_name": [
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
                "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
            ],
            "amc": ["Axis Mutual Fund", "Axis Mutual Fund", "PPFAS Mutual Fund"],
            "category": ["Large Cap", "Large Cap", "Flexi Cap"],
            "plan_type": ["Regular", "Direct", "Direct"],
            "option_type": ["Growth", "Growth", "Growth"],
            "isin_growth": ["INF846K01DP8", "INF846K01EW2", "INF879O01027"],
            "regular_ter_pct": [1.58, 1.58, 1.33],
            "direct_ter_pct": [0.49, 0.49, 0.58],
            "paired_scheme_code": ["119551", "119550", "122640"],
            "ter_spread_pct": [1.09, 1.09, 0.75],
        }
    )
    ter_df.to_parquet(mf_dir / "amfi_ter_map.parquet", index=False)

    # Exact frozen SCHEME_HOLDINGS_COLS schema
    holdings_df = pd.DataFrame(
        {
            "disclosure_month": ["2026-03-01"] * 6,
            "scheme_code": [
                "119550",
                "119550",
                "119550",
                "122639",
                "122639",
                "122639",
            ],
            "amc": [
                "Axis Mutual Fund",
                "Axis Mutual Fund",
                "Axis Mutual Fund",
                "PPFAS Mutual Fund",
                "PPFAS Mutual Fund",
                "PPFAS Mutual Fund",
            ],
            "isin": [
                "INE002A01018",  # Reliance (shared with direct + MF2)
                "INE040A01034",  # HDFC Bank (shared with MF2)
                "INE009A01021",  # Infosys (only MF1)
                "INE002A01018",  # Reliance (shared with direct + MF1)
                "INE040A01034",  # HDFC Bank (shared with MF1)
                "INE154A01025",  # ITC (only MF2)
            ],
            "instrument_name": [
                "Reliance Industries Ltd",
                "HDFC Bank Ltd",
                "Infosys Ltd",
                "Reliance Industries Ltd",
                "HDFC Bank Ltd",
                "ITC Ltd",
            ],
            "asset_class": ["EQUITY"] * 6,
            "sector": [
                "Energy",
                "Financial Services",
                "Information Technology",
                "Energy",
                "Financial Services",
                "FMCG",
            ],
            "weight_pct": [10.0, 8.0, 6.0, 5.0, 12.0, 7.0],
            "market_value_lakhs": [40000.0, 32000.0, 24000.0, 25000.0, 60000.0, 35000.0],
        }
    )
    holdings_df.to_parquet(mf_dir / "scheme_holdings_202603.parquet", index=False)

    return LakeClient(lake_dir=tmp_path, lake_url="")


# ---------------------------------------------------------------------------
# 1. Unified look-through merging, sector exposure & overlap matrix math
# ---------------------------------------------------------------------------


def test_unified_lookthrough_sector_exposure_and_overlap(tmp_path: Path) -> None:
    lake = _seed_mf_lake(tmp_path)
    try:
        direct_equities = [
            {
                "isin": "INE002A01018",
                "symbol": "RELIANCE.NS",
                "name": "Reliance Industries Ltd",
                "sector": "Energy",
                "value_inr": 100_000.0,
            },
            {
                "symbol": "TCS.NS",
                "name": "Tata Consultancy Services",
                "sector": "Information Technology",
                "value_inr": 50_000.0,
            },
        ]
        mutual_funds = [
            {
                "scheme_code": "119550",
                "isin": "INF846K01DP8",
                "value_inr": 200_000.0,
            },
            {
                "scheme_code": "122639",
                "isin": "INF879O01027",
                "value_inr": 150_000.0,
            },
        ]

        res = compute_portfolio_xray(
            direct_equities,
            mutual_funds,
            lake=lake,
            expected_cagr_pct=12.0,
        )

        # Portfolio totals: 150k direct + 350k MF = 500k total
        assert res["direct_equity_value_inr"] == pytest.approx(150_000.0)
        assert res["mutual_fund_value_inr"] == pytest.approx(350_000.0)
        assert res["total_value_inr"] == pytest.approx(500_000.0)
        assert res["warnings"] == []

        # Look-through holdings:
        # Reliance: 100k direct + 10% of 200k (20k) + 5% of 150k (7.5k) = 127,500 -> 25.5%
        # TCS: 50k direct = 50,000 -> 10.0%
        # HDFC Bank: 8% of 200k (16k) + 12% of 150k (18k) = 34,000 -> 6.8%
        # Infosys: 6% of 200k = 12,000 -> 2.4%
        # ITC: 7% of 150k = 10,500 -> 2.1%
        lt = res["lookthrough_holdings"]
        assert [h["total_value_inr"] for h in lt] == sorted(
            [h["total_value_inr"] for h in lt], reverse=True
        )
        by_isin = {h["isin"]: h for h in lt if h["isin"]}
        rel = by_isin["INE002A01018"]
        assert rel["direct_value_inr"] == pytest.approx(100_000.0)
        assert rel["mf_value_inr"] == pytest.approx(27_500.0)
        assert rel["total_value_inr"] == pytest.approx(127_500.0)
        assert rel["total_weight_pct"] == pytest.approx(25.5)
        assert len(rel["sources"]) == 3

        hdfc = by_isin["INE040A01034"]
        assert hdfc["direct_value_inr"] == pytest.approx(0.0)
        assert hdfc["mf_value_inr"] == pytest.approx(34_000.0)
        assert hdfc["total_weight_pct"] == pytest.approx(6.8)
        assert len(hdfc["sources"]) == 2

        # Sector exposure:
        # Energy = 127,500 (25.5%)
        # IT = 50,000 + 12,000 = 62,000 (12.4%)
        # Financial Services = 34,000 (6.8%)
        # FMCG = 10,500 (2.1%)
        sectors = {s["sector"]: s for s in res["sector_exposure"]}
        assert [s["value_inr"] for s in res["sector_exposure"]] == sorted(
            [s["value_inr"] for s in res["sector_exposure"]], reverse=True
        )
        assert sectors["Energy"]["value_inr"] == pytest.approx(127_500.0)
        assert sectors["Energy"]["weight_pct"] == pytest.approx(25.5)
        assert sectors["Information Technology"]["value_inr"] == pytest.approx(62_000.0)
        assert sectors["Information Technology"]["weight_pct"] == pytest.approx(12.4)
        assert sectors["Financial Services"]["value_inr"] == pytest.approx(34_000.0)
        assert sectors["FMCG"]["value_inr"] == pytest.approx(10_500.0)

        # Overlap matrix between 119550 and 122639:
        # Reliance: min(10.0, 5.0) = 5.0
        # HDFC Bank: min(8.0, 12.0) = 8.0
        # Total overlap = 13.0%
        assert len(res["overlap_matrix"]) == 1
        pair = res["overlap_matrix"][0]
        assert pair["scheme_a"] == "119550"
        assert pair["scheme_b"] == "122639"
        assert pair["overlap_pct"] == pytest.approx(13.0)
        common_isins = {c["isin"] for c in pair["common_holdings"]}
        assert common_isins == {"INE002A01018", "INE040A01034"}
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 2. Regular-vs-Direct TER audit math using AMFI_TER_MAP_COLS
# ---------------------------------------------------------------------------


def test_ter_audit_regular_vs_direct_math_and_isin_growth(tmp_path: Path) -> None:
    lake = _seed_mf_lake(tmp_path)
    try:
        # Pass ISIN only (matching isin_growth) for Regular plan + Direct plan
        mutual_funds = [
            {"isin": "INF846K01DP8", "value_inr": 500_000.0},  # Regular: 1.58% vs 0.49%, spread 1.09%
            {"isin": "INF879O01027", "value_inr": 300_000.0},  # Direct: 0.58%
        ]

        cagr = 12.0
        res = compute_portfolio_xray(
            [],
            mutual_funds,
            lake=lake,
            expected_cagr_pct=cagr,
        )

        ter = res["ter_audit"]
        assert ter["regular_plan_count"] == 1
        assert len(ter["schemes"]) == 2

        reg_entry = ter["schemes"][0]
        assert reg_entry["scheme_code"] == "119550"
        assert reg_entry["plan_type"] == "Regular"
        assert reg_entry["regular_ter_pct"] == pytest.approx(1.58)
        assert reg_entry["direct_ter_pct"] == pytest.approx(0.49)
        assert reg_entry["ter_spread_pct"] == pytest.approx(1.09)
        assert reg_entry["paired_scheme_code"] == "119551"

        expected_annual_drag = 500_000.0 * (1.09 / 100.0)
        expected_10y_savings = 500_000.0 * (
            ((1.0 + (cagr - 0.49) / 100.0) ** 10)
            - ((1.0 + (cagr - 1.58) / 100.0) ** 10)
        )
        assert reg_entry["annual_drag_inr"] == pytest.approx(expected_annual_drag, abs=0.05)
        assert reg_entry["ten_year_compounded_savings_inr"] == pytest.approx(
            expected_10y_savings, abs=0.5
        )

        dir_entry = ter["schemes"][1]
        assert dir_entry["scheme_code"] == "122639"
        assert dir_entry["plan_type"] == "Direct"
        assert dir_entry["annual_drag_inr"] == pytest.approx(0.0)
        assert dir_entry["ten_year_compounded_savings_inr"] == pytest.approx(0.0)

        assert ter["total_annual_ter_drag_inr"] == pytest.approx(expected_annual_drag, abs=0.05)
        assert ter["total_10y_compounded_savings_inr"] == pytest.approx(
            expected_10y_savings, abs=0.5
        )
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 3. Missing lake data fail-closed behavior
# ---------------------------------------------------------------------------


def test_missing_lake_data_fails_closed_with_warnings(tmp_path: Path) -> None:
    empty_lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        res = compute_portfolio_xray(
            direct_equities=[
                {"isin": "INE002A01018", "name": "Reliance Industries Ltd", "sector": "Energy", "value_inr": 100_000.0}
            ],
            mutual_funds=[
                {"scheme_code": "999999", "name": "Unknown Scheme", "value_inr": 200_000.0}
            ],
            lake=empty_lake,
        )

        assert res["total_value_inr"] == pytest.approx(300_000.0)
        assert res["direct_equity_value_inr"] == pytest.approx(100_000.0)
        assert res["mutual_fund_value_inr"] == pytest.approx(200_000.0)

        # No fabricated holdings for Unknown Scheme
        assert len(res["lookthrough_holdings"]) == 1
        assert res["lookthrough_holdings"][0]["isin"] == "INE002A01018"
        assert res["overlap_matrix"] == []

        # No fabricated TER numbers
        ter_scheme = res["ter_audit"]["schemes"][0]
        assert ter_scheme["plan_type"] is None
        assert ter_scheme["regular_ter_pct"] is None
        assert ter_scheme["direct_ter_pct"] is None
        assert ter_scheme["ter_spread_pct"] is None
        assert ter_scheme["annual_drag_inr"] is None
        assert ter_scheme["ten_year_compounded_savings_inr"] is None
        assert res["ter_audit"]["regular_plan_count"] == 0
        assert res["ter_audit"]["total_annual_ter_drag_inr"] == pytest.approx(0.0)

        # Explicit warnings emitted for both missing TER and missing holdings
        assert len(res["warnings"]) >= 2
        joined = " ".join(res["warnings"]).lower()
        assert "ter" in joined
        assert "holdings" in joined
    finally:
        empty_lake.close()


# ---------------------------------------------------------------------------
# 4. FastAPI route tests (POST /xray & GET /portfolios/{id}/xray)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fastapi_post_xray_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import main as main_module

    lake = _seed_mf_lake(tmp_path)
    monkeypatch.setattr(mf_xray_service, "_resolve_lake", lambda _lake=None: lake)

    try:
        transport = ASGITransport(app=main_module.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/mutual-funds/xray",
                json={
                    "direct_equities": [
                        {
                            "isin": "INE002A01018",
                            "name": "Reliance Industries Ltd",
                            "sector": "Energy",
                            "value_inr": 100_000.0,
                        }
                    ],
                    "mutual_funds": [
                        {"scheme_code": "119550", "value_inr": 200_000.0},
                        {"scheme_code": "122639", "value_inr": 100_000.0},
                    ],
                    "expected_cagr_pct": 12.0,
                },
            )

        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        assert body["total_value_inr"] == pytest.approx(400_000.0)
        assert body["ter_audit"]["regular_plan_count"] == 1
        assert len(body["overlap_matrix"]) == 1
        assert body["overlap_matrix"][0]["overlap_pct"] == pytest.approx(13.0)
    finally:
        lake.close()


@pytest.mark.asyncio
async def test_fastapi_get_portfolio_xray_route_and_404(
    test_db: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main as main_module

    lake = _seed_mf_lake(tmp_path)
    monkeypatch.setattr(mf_xray_service, "_resolve_lake", lambda _lake=None: lake)

    # Seed SQLite with 1 direct equity + 2 MFs (one by INF ISIN, one by scheme code)
    test_db.add_all(
        [
            PortfolioPosition(
                ticker="INE002A01018",
                custom_name="Reliance Industries Ltd",
                weight=0.25,
                quantity=40.0,
                buy_price=2400.0,
                last_price=2500.0,
                market_value=100_000.0,
                sector="Energy",
                industry="Oil & Gas",
                region="IN",
            ),
            PortfolioPosition(
                ticker="INF846K01DP8",
                custom_name="Axis Bluechip Regular",
                weight=0.50,
                quantity=2000.0,
                buy_price=95.0,
                last_price=100.0,
                market_value=200_000.0,
                sector="Mutual Fund",
                industry="Large Cap",
                region="IN",
            ),
            PortfolioPosition(
                ticker="122639",
                custom_name="PPFAS Flexi Cap Direct",
                weight=0.25,
                quantity=1000.0,
                buy_price=90.0,
                last_price=100.0,
                market_value=100_000.0,
                sector="Mutual Fund",
                industry="Flexi Cap",
                region="IN",
            ),
        ]
    )
    await test_db.commit()

    async def _override_db():
        yield test_db

    main_module.app.dependency_overrides[get_db_session] = _override_db
    try:
        transport = ASGITransport(app=main_module.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            ok_resp = await client.get("/api/v1/mutual-funds/portfolios/default/xray")
            missing_resp = await client.get("/api/v1/mutual-funds/portfolios/nonexistent-999/xray")

        assert ok_resp.status_code == 200
        data = ok_resp.json()
        assert data["portfolio_id"] == "default"
        assert data["direct_equity_value_inr"] == pytest.approx(100_000.0)
        assert data["mutual_fund_value_inr"] == pytest.approx(300_000.0)
        assert data["total_value_inr"] == pytest.approx(400_000.0)
        assert data["ter_audit"]["regular_plan_count"] == 1
        assert len(data["overlap_matrix"]) == 1
        assert data["overlap_matrix"][0]["overlap_pct"] == pytest.approx(13.0)

        # Direct service call raises PortfolioNotFoundError (subclass of ValueError)
        with pytest.raises(PortfolioNotFoundError):
            await compute_portfolio_id_xray(test_db, "does-not-exist", lake=lake)

        assert missing_resp.status_code == 404
    finally:
        main_module.app.dependency_overrides.pop(get_db_session, None)
        lake.close()


@pytest.mark.asyncio
async def test_portfolio_id_xray_resolves_equity_isin_and_skips_cost_basis_mv(
    test_db: AsyncSession,
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    lake = _seed_mf_lake(tmp_path)
    lake.resolve = lambda q: SimpleNamespace(
        isin="INE002A01018" if "RELIANCE" in str(q).upper() else None
    )

    try:
        test_db.add_all(
            [
                PortfolioPosition(
                    ticker="RELIANCE.NS",
                    custom_name="Reliance Industries Ltd",
                    weight=0.50,
                    quantity=40.0,
                    buy_price=2400.0,
                    last_price=2500.0,
                    market_value=100_000.0,
                    sector="Energy",
                    industry="Oil & Gas",
                    region="IN",
                ),
                # Unpriced position with only buy_price must NOT be valued at cost basis
                PortfolioPosition(
                    ticker="UNPRICED.NS",
                    custom_name="Unpriced Corp",
                    weight=0.0,
                    quantity=10.0,
                    buy_price=500.0,
                    last_price=None,
                    market_value=None,
                    sector="Other",
                    industry="Other",
                    region="IN",
                ),
                PortfolioPosition(
                    ticker="122639",
                    custom_name="PPFAS Flexi Cap Direct",
                    weight=0.50,
                    quantity=1000.0,
                    buy_price=90.0,
                    last_price=100.0,
                    market_value=100_000.0,
                    sector="Mutual Fund",
                    industry="Flexi Cap",
                    region="IN",
                ),
            ]
        )
        await test_db.commit()

        xray = await compute_portfolio_id_xray(test_db, "default", lake=lake)
        assert xray["direct_equity_value_inr"] == pytest.approx(100_000.0)
        assert xray["mutual_fund_value_inr"] == pytest.approx(100_000.0)
        assert xray["total_value_inr"] == pytest.approx(200_000.0)

        rel = next(
            h for h in xray["lookthrough_holdings"] if h["isin"] == "INE002A01018"
        )
        assert rel["direct_value_inr"] == pytest.approx(100_000.0)
        assert rel["mf_value_inr"] == pytest.approx(5_000.0)
        assert rel["total_value_inr"] == pytest.approx(105_000.0)

        assert any("UNPRICED.NS" in w for w in xray["warnings"])
    finally:
        lake.close()
