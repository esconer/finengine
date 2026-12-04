"""Focused offline unit tests for FE-BE-RESEARCH service upgrades."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.models.database import Base
from app.services.company_data_service import CompanyDataService
from app.services.data_service import DataService, canonical_ticker
from app.services.equity_research_service import EquityResearchService
from app.services.india_data_service import IndiaDataService


@pytest.fixture
async def in_memory_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


# ---------------------------------------------------------------------------
# 1. data_service.py: Indian index routing via _is_indian_ticker()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "symbol",
    ["^NSEI", "^BSESN", "^NSEBANK", "NIFTY 50", " nifty 50 ", "^nsei", "RELIANCE.NS", "TCS.BO", "INFY"],
)
def test_is_indian_ticker_recognizes_indian_indices_and_equities(symbol: str) -> None:
    svc = DataService(None)  # type: ignore[arg-type]
    assert svc._is_indian_ticker(symbol) is True


@pytest.mark.parametrize("symbol", ["AAPL", "MSFT", "^GSPC", "^DJI", "FOO.NSX"])
def test_is_indian_ticker_rejects_non_indian_symbols(symbol: str) -> None:
    svc = DataService(None)  # type: ignore[arg-type]
    assert svc._is_indian_ticker(symbol) is False


def test_canonical_ticker_preserves_index_symbols() -> None:
    assert canonical_ticker("^NSEI") == "^NSEI"
    assert canonical_ticker("^BSESN") == "^BSESN"
    assert canonical_ticker("^NSEBANK") == "^NSEBANK"


# ---------------------------------------------------------------------------
# 2. equity_research_service.py: NaN->None shareholding, live peers, safe SWOT
# ---------------------------------------------------------------------------


def _make_mock_profile(
    *,
    peers=None,
    promoter_holding: float | None = 50.3,
    promoter_pledged: float | None = None,
    q_df: pd.DataFrame | None = None,
    y_df: pd.DataFrame | None = None,
):
    ratios = SimpleNamespace(
        current_price=2800.0,
        market_cap=1900000.0,
        high_52w=3024.0,
        low_52w=2220.0,
        stock_pe=27.5,
        book_value=1200.0,
        dividend_yield=0.35,
        roce=10.5,
        roe=9.2,
        face_value=10.0,
        debt_to_equity=0.4,
        peg_ratio=1.5,
        eps_ttm=101.8,
        promoter_holding=promoter_holding,
        promoter_pledged=promoter_pledged,
    )
    q_frame = q_df if q_df is not None else pd.DataFrame()
    y_frame = y_df if y_df is not None else pd.DataFrame()
    return SimpleNamespace(
        symbol="RELIANCE",
        name="Reliance Industries Ltd",
        about="Energy and digital conglomerate",
        website="https://ril.com",
        bse_code="500325",
        nse_symbol="RELIANCE",
        sector="Energy",
        industry_group="Oil & Gas",
        industry="Refineries",
        sub_industry="Integrated",
        indices=["NIFTY 50"],
        ratios=ratios,
        cagrs={},
        analysis=SimpleNamespace(pros=["Strong cash flow"], cons=[]),
        peers=peers if peers is not None else [],
        concalls=[],
        annual_reports=[],
        credit_ratings=[],
        shareholding=SimpleNamespace(to_dataframe=lambda orient="columns": q_frame, rows={}),
        shareholding_yearly=SimpleNamespace(to_dataframe=lambda orient="columns": y_frame, rows={}),
    )


@pytest.mark.asyncio
async def test_shareholding_preserves_none_for_missing_vs_true_zero() -> None:
    q_df = pd.DataFrame(
        {
            "2024-09-30": [50.3, np.nan, 0.0, np.inf],
            "2024-12-31": [50.1, 1.25, "bad", -np.inf],
        },
        index=["Promoters+", "Promoter Pledged", "FIIs+", "DIIs+"],
    )
    y_df = pd.DataFrame(
        {
            "2024-03-31": [50.3, np.nan, 0.0],
        },
        index=["Promoters+", "Promoter Pledged", "Public+"],
    )
    profile = _make_mock_profile(q_df=q_df, y_df=y_df)

    with (
        patch("app.services.equity_research_service.bf.Ticker", return_value=SimpleNamespace()),
        patch(
            "app.services.equity_research_service.MarketDataGateway.get_profile_sync",
            return_value=profile,
        ),
    ):
        svc = EquityResearchService()
        result = await svc.get_shareholding("RELIANCE")

    q0, q1 = result["quarterly"]["chart_series"]
    assert q0["promoters"] == 50.3
    assert q0["promoter_pledged"] is None
    assert q0["fiis"] == 0.0
    assert q0["diis"] is None

    assert q1["promoter_pledged"] == 1.25
    assert q1["fiis"] is None
    assert q1["diis"] is None

    y0 = result["yearly"]["chart_series"][0]
    assert y0["promoters"] == 50.3
    assert y0["promoter_pledged"] is None
    assert y0["public"] == 0.0


@pytest.mark.asyncio
async def test_full_profile_uses_live_peers_and_swot_when_available() -> None:
    profile = _make_mock_profile(peers=[], promoter_pledged=float("nan"))

    peers_df = pd.DataFrame(
        [
            {"name": "ONGC", "cmp": 265.0, "pe": 8.4, "roce": np.nan},
            {"name": "IOC", "cmp": 140.0, "pe": np.inf, "roce": 11.2},
        ]
    )
    strengths_df = pd.DataFrame({"Strengths": ["Strong ROE", "Low debt"]})
    strengths_df.attrs["bfinance_trendlyne_swot_heading"] = "Strengths (2)"
    weaknesses_df = pd.DataFrame({"Weaknesses": ["Cyclical margins"]})
    weaknesses_df.attrs["bfinance_trendlyne_swot_heading"] = "Weaknesses (1)"

    ticker_obj = SimpleNamespace(
        info={},
        custom_ratios={"piotroski_score": 7, "graham_number": 3100.0},
        peers=peers_df,
        trendlyne_swot=lambda: {"strengths": strengths_df, "weaknesses": weaknesses_df},
    )

    with (
        patch("app.services.equity_research_service.bf.Ticker", return_value=ticker_obj),
        patch(
            "app.services.equity_research_service.MarketDataGateway.get_profile_sync",
            return_value=profile,
        ),
    ):
        svc = EquityResearchService()
        res = await svc.get_full_profile("RELIANCE.NS")

    assert res["promoter_pledged"] is None
    assert len(res["peers"]) == 2
    assert res["peers"][0]["name"] == "ONGC"
    assert res["peers"][0]["roce"] is None
    assert res["peers"][1]["pe"] is None

    assert res["swot"] is not None
    assert res["swot"]["strengths"]["heading"] == "Strengths (2)"
    assert res["swot"]["strengths"]["count"] == 2
    assert res["swot"]["strengths"]["items"] == ["Strong ROE", "Low debt"]
    assert res["swot"]["weaknesses"]["count"] == 1


@pytest.mark.asyncio
async def test_full_profile_survives_swot_and_peers_errors() -> None:
    profile = _make_mock_profile(peers=[], promoter_pledged=0.0)

    class _FlakyTicker:
        info: dict = {}
        custom_ratios: dict = {"piotroski_score": 6}

        @property
        def peers(self):
            raise RuntimeError("screener timeout")

        def trendlyne_swot(self):
            raise RuntimeError("trendlyne 503")

    with (
        patch("app.services.equity_research_service.bf.Ticker", return_value=_FlakyTicker()),
        patch(
            "app.services.equity_research_service.MarketDataGateway.get_profile_sync",
            return_value=profile,
        ),
    ):
        svc = EquityResearchService()
        res = await svc.get_full_profile("RELIANCE.NS")

    assert res["name"] == "Reliance Industries Ltd"
    assert res["promoter_pledged"] == 0.0
    assert res["peers"] == []
    assert res["swot"] is None


# ---------------------------------------------------------------------------
# 3. company_data_service.py: lake_first policy wrapper for 12Y financials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_financial_statements_wraps_bfinance_in_lake_first_policy() -> None:
    observed_policies: list[str] = []
    policy_active_during_fetch: list[bool] = []
    state = {"active": False}

    @contextmanager
    def _fake_policy(mode: str):
        observed_policies.append(mode)
        state["active"] = True
        try:
            yield
        finally:
            state["active"] = False

    years = [f"{yr}-03-31" for yr in range(2015, 2027)]
    df_12y = pd.DataFrame(
        [[1000.0 + i * 100.0 for i in range(12)], [np.nan if i == 0 else 200.0 + i for i in range(12)]],
        index=["Revenue", "Net Income"],
        columns=years,
    )

    class _FakeTicker:
        def __init__(self, sym: str):
            self.sym = sym

        def get_income_stmt(self, freq: str = "yearly"):
            policy_active_during_fetch.append(state["active"])
            return df_12y

    with (
        patch("bfinance.policy", side_effect=_fake_policy),
        patch("bfinance.Ticker", side_effect=_FakeTicker),
    ):
        svc = CompanyDataService()
        res = await svc.get_financial_statements(
            "HDFCBANK.NS",
            statement="income",
            freq="annual",
            source_order=["bfinance"],
        )

    assert observed_policies == ["lake_first"]
    assert policy_active_during_fetch == [True]
    assert res["source"] == "bfinance"
    assert len(res["periods"]) == 12
    assert res["metrics"]["Net Income"]["2015-03-31"] is None
    assert res["metrics"]["Revenue"]["2026-03-31"] == 2100.0


# ---------------------------------------------------------------------------
# 4. india_data_service.py: Lake FII/DII & monthly FPI enrichment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_institutional_flows_enriches_empty_sqlite_from_lake(in_memory_db: AsyncSession) -> None:
    lake_fii_df = pd.DataFrame(
        [
            {"category": "FII/FPI", "netValue": -1250.5},
            {"category": "DII", "netValue": 2100.25},
            {"category": "FII/FPI", "netValue": np.inf},
            {"category": "DII", "netValue": 900.0},
        ],
        index=pd.to_datetime(["2026-01-02", "2026-01-02", "2026-01-03", "2026-01-03"]),
    )
    lake_fpi_df = pd.DataFrame(
        [
            {"EquityNet_Cr": -25000.0, "DebtNet_Cr": 19000.0},
            {"EquityNet_Cr": 1500.0, "DebtNet_Cr": np.nan},
        ],
        index=pd.to_datetime(["2025-11-30", "2025-12-31"]),
    )
    fake_lake = MagicMock()
    fake_lake.fii_dii_flows.return_value = lake_fii_df
    fake_lake.fpi_monthly_flows.return_value = lake_fpi_df

    with patch("app.services.india_data_service._get_bfinance_lake", return_value=fake_lake):
        svc = IndiaDataService(in_memory_db)
        meta = await svc.get_institutional_flows(lookback_days=5, return_metadata=True)

    assert meta["source"] == "bfinance_lake"
    assert meta["count"] == 2
    assert meta["data_status"] == "partial"
    assert meta["flows"][0]["date"] == "2026-01-02"
    assert meta["flows"][0]["fii_net_crores"] == -1250.5
    assert meta["flows"][0]["dii_net_crores"] == 2100.25
    assert meta["flows"][0]["total_net_crores"] == 849.75
    # Inf on 2026-01-03 FII leg must remain None (not 0.0)
    assert meta["flows"][1]["date"] == "2026-01-03"
    assert meta["flows"][1]["fii_net_crores"] is None
    assert meta["flows"][1]["dii_net_crores"] == 900.0
    assert meta["incomplete_dates"] == ["2026-01-03"]

    assert len(meta["monthly_fpi_flows"]) == 2
    assert meta["monthly_fpi_flows"][0]["month"] == "2025-11"
    assert meta["monthly_fpi_flows"][0]["equity_net_crores"] == -25000.0
    assert meta["monthly_fpi_flows"][1]["debt_net_crores"] is None


@pytest.mark.asyncio
async def test_institutional_flows_merges_sparse_sqlite_with_lake(in_memory_db: AsyncSession) -> None:
    svc = IndiaDataService(in_memory_db)
    await svc.ingest_institutional_flow(datetime(2026, 1, 2), "FII", 5000.0, 4000.0)  # net +1000

    lake_fii_df = pd.DataFrame(
        [
            {"category": "FII/FPI", "netValue": 9999.0},  # SQLite takes precedence for FII on Jan 2
            {"category": "DII", "netValue": 450.0},  # fills missing DII leg on Jan 2
            {"category": "FII/FPI", "netValue": -300.0},
            {"category": "DII", "netValue": 800.0},
        ],
        index=pd.to_datetime(["2026-01-02", "2026-01-02", "2026-01-03", "2026-01-03"]),
    )
    fake_lake = MagicMock()
    fake_lake.fii_dii_flows.return_value = lake_fii_df
    fake_lake.fpi_monthly_flows.return_value = pd.DataFrame()

    with patch("app.services.india_data_service._get_bfinance_lake", return_value=fake_lake):
        meta = await svc.get_institutional_flows(lookback_days=5, return_metadata=True)

    assert meta["source"] == "sqlite+bfinance_lake"
    assert meta["count"] == 2
    assert meta["data_status"] == "available"
    assert meta["flows"][0]["fii_net_crores"] == 1000.0  # preserved from SQLite
    assert meta["flows"][0]["dii_net_crores"] == 450.0  # enriched from Lake
    assert meta["flows"][0]["total_net_crores"] == 1450.0


@pytest.mark.asyncio
async def test_institutional_flows_degrades_gracefully_when_lake_fails(in_memory_db: AsyncSession) -> None:
    svc = IndiaDataService(in_memory_db)
    await svc.ingest_institutional_flow(datetime(2026, 1, 5), "FII", 3000.0, 2000.0)
    await svc.ingest_institutional_flow(datetime(2026, 1, 5), "DII", 2500.0, 1500.0)

    failing_lake = MagicMock()
    failing_lake.fii_dii_flows.side_effect = RuntimeError("SSL offline")
    failing_lake.fpi_monthly_flows.side_effect = RuntimeError("SSL offline")

    with patch("app.services.india_data_service._get_bfinance_lake", return_value=failing_lake):
        meta = await svc.get_institutional_flows(lookback_days=10, return_metadata=True)
        monthly = await svc.get_monthly_fpi_flows(limit_months=6)

    assert meta["source"] == "sqlite"
    assert meta["count"] == 1
    assert meta["data_status"] == "available"
    assert meta["monthly_fpi_flows"] == []
    assert monthly == []
