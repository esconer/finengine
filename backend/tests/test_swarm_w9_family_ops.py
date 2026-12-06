"""Tests for W9-FE-FAMILY-POLISH:
1. Local SQLite multi-portfolio / family consolidated view service & endpoint.
2. SQLite PRAGMA optimize, PASSIVE WAL checkpoint, and quick_check maintenance ops.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import Base, get_db_session
from app.services.family_portfolio_service import (
    add_family_position,
    build_family_consolidated_view,
    create_family_portfolio,
)
from app.services.sqlite_backup_service import (
    SQLiteBackupService,
    get_sqlite_backup_service,
    run_sqlite_maintenance,
)
from main import app


async def _make_temp_async_session(tmp_path: Path):
    db_file = tmp_path / "family_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    return engine, session_factory


async def _seed_three_family_portfolios(db: AsyncSession) -> dict[str, int]:
    pf_self = await create_family_portfolio(db, "Self", member_type="self")
    pf_spouse = await create_family_portfolio(db, "Spouse", member_type="spouse")
    pf_huf = await create_family_portfolio(db, "HUF", member_type="huf")

    # Self: RELIANCE (Energy), TCS (IT), HDFCBANK (Financials)
    await add_family_position(
        db, pf_self.id, "RELIANCE", 10, buy_price=2400.0, last_price=2800.0, sector="Energy"
    )
    await add_family_position(
        db, pf_self.id, "TCS.NS", 5, buy_price=3600.0, last_price=4000.0, sector="IT"
    )
    await add_family_position(
        db, pf_self.id, "HDFCBANK.NS", 20, buy_price=1500.0, last_price=1700.0, sector="Financials"
    )

    # Spouse: RELIANCE (overlap x3), TCS (overlap x2), INFY (unique, missing sector -> Unclassified)
    await add_family_position(
        db, pf_spouse.id, "reliance.ns", 20, buy_price=2550.0, last_price=2800.0, sector="Energy"
    )
    await add_family_position(
        db, pf_spouse.id, "TCS", 15, buy_price=3800.0, last_price=4000.0, sector="IT"
    )
    await add_family_position(
        db, pf_spouse.id, "INFY.NS", 10, buy_price=1400.0, last_price=1600.0, sector=None
    )

    # HUF: RELIANCE (overlap x3), HDFCBANK (overlap x2), PRIVCO (unpriced -> honest None)
    await add_family_position(
        db, pf_huf.id, "RELIANCE.NS", 10, buy_price=2700.0, last_price=2800.0, sector="Energy"
    )
    await add_family_position(
        db, pf_huf.id, "HDFCBANK", 10, buy_price=1650.0, last_price=1700.0, sector="Financials"
    )
    await add_family_position(
        db, pf_huf.id, "PRIVCO", 50, buy_price=100.0, last_price=None, sector="Unknown"
    )

    await db.commit()
    return {"self": pf_self.id, "spouse": pf_spouse.id, "huf": pf_huf.id}


def _create_wal_sqlite_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, val REAL);")
        conn.executemany(
            "INSERT INTO items (name, val) VALUES (?, ?)",
            [(f"item_{i}", float(i) * 1.5) for i in range(100)],
        )
        conn.commit()
    finally:
        conn.close()


class TestFamilyPortfolioConsolidation:
    @pytest.mark.asyncio
    async def test_three_portfolio_consolidation_overlap_cost_and_sectors(self, tmp_path: Path):
        engine, session_factory = await _make_temp_async_session(tmp_path)
        try:
            async with session_factory() as db:
                ids = await _seed_three_family_portfolios(db)
                view = await build_family_consolidated_view(db)

                assert view["portfolio_count"] == 3
                assert view["total_positions"] == 9
                assert view["unique_ticker_count"] == 5
                assert view["overlapping_ticker_count"] == 3
                assert view["unpriced_position_count"] == 1
                assert view["valuation_complete"] is False

                # Expected priced market values:
                # Self: 10*2800 (28000) + 5*4000 (20000) + 20*1700 (34000) = 82,000
                # Spouse: 20*2800 (56000) + 15*4000 (60000) + 10*1600 (16000) = 132,000
                # HUF: 10*2800 (28000) + 10*1700 (17000) = 45,000 (PRIVCO unpriced)
                # Total family priced MV = 259,000
                assert view["total_market_value"] == pytest.approx(259000.0, abs=0.01)

                pf_by_name = {p["name"]: p for p in view["portfolios"]}
                assert pf_by_name["Self"]["id"] == ids["self"]
                assert pf_by_name["Self"]["total_market_value"] == pytest.approx(82000.0, abs=0.01)
                assert pf_by_name["Spouse"]["total_market_value"] == pytest.approx(132000.0, abs=0.01)
                assert pf_by_name["HUF"]["total_market_value"] == pytest.approx(45000.0, abs=0.01)
                assert pf_by_name["HUF"]["unpriced_position_count"] == 1

                weight_sum = sum(p["weight_in_family_pct"] for p in view["portfolios"])
                assert weight_sum == pytest.approx(100.0, abs=0.01)

                # Consolidated holdings checks
                holdings = {h["ticker"]: h for h in view["consolidated_holdings"]}
                rel = holdings["RELIANCE.NS"]
                assert rel["total_quantity"] == pytest.approx(40.0)
                # Weighted avg cost: (10*2400 + 20*2550 + 10*2700) / 40 = 102000 / 40 = 2550.0
                assert rel["total_cost_basis"] == pytest.approx(102000.0, abs=0.01)
                assert rel["weighted_avg_cost"] == pytest.approx(2550.0, abs=1e-4)
                assert rel["market_value"] == pytest.approx(112000.0, abs=0.01)
                assert rel["unrealized_pnl"] == pytest.approx(10000.0, abs=0.01)
                assert rel["held_in_portfolios"] == ["Self", "Spouse", "HUF"]

                # Honest None for unpriced holding (never fabricated 0.0)
                priv = holdings["PRIVCO"]
                assert priv["market_value"] is None
                assert priv["unrealized_pnl"] is None
                assert priv["weight_pct"] is None
                assert priv["total_cost_basis"] == pytest.approx(5000.0, abs=0.01)
                assert priv["sector"] == "Unclassified"

                # Overlapping tickers (>= 2 portfolios)
                overlaps = {o["ticker"]: o for o in view["overlapping_tickers"]}
                assert set(overlaps.keys()) == {"RELIANCE.NS", "TCS.NS", "HDFCBANK.NS"}
                assert overlaps["RELIANCE.NS"]["portfolio_count"] == 3
                assert overlaps["TCS.NS"]["held_in_portfolios"] == ["Self", "Spouse"]
                assert overlaps["HDFCBANK.NS"]["held_in_portfolios"] == ["Self", "HUF"]
                assert overlaps["RELIANCE.NS"]["combined_weight_pct"] == pytest.approx(
                    (112000.0 / 259000.0) * 100.0, abs=0.01
                )

                # Sector allocation rollup (INFY + PRIVCO -> Unclassified)
                sectors = {s["sector"]: s for s in view["sector_allocation"]}
                assert set(sectors.keys()) == {"Energy", "IT", "Financials", "Unclassified"}
                assert sectors["Energy"]["market_value"] == pytest.approx(112000.0, abs=0.01)
                assert sectors["IT"]["market_value"] == pytest.approx(80000.0, abs=0.01)
                assert sectors["Financials"]["market_value"] == pytest.approx(51000.0, abs=0.01)
                assert sectors["Unclassified"]["market_value"] == pytest.approx(16000.0, abs=0.01)
                assert sectors["Unclassified"]["tickers"] == ["INFY.NS", "PRIVCO"]
                sec_weight_sum = sum(s["weight_pct"] for s in view["sector_allocation"])
                assert sec_weight_sum == pytest.approx(100.0, abs=0.01)
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_portfolio_ids_filter(self, tmp_path: Path):
        engine, session_factory = await _make_temp_async_session(tmp_path)
        try:
            async with session_factory() as db:
                ids = await _seed_three_family_portfolios(db)
                filtered = await build_family_consolidated_view(
                    db, portfolio_ids=[ids["self"], ids["huf"]]
                )

                assert filtered["portfolio_count"] == 2
                assert [p["name"] for p in filtered["portfolios"]] == ["Self", "HUF"]
                # TCS is only in Self now, so only RELIANCE and HDFCBANK overlap
                overlap_tickers = {o["ticker"] for o in filtered["overlapping_tickers"]}
                assert overlap_tickers == {"RELIANCE.NS", "HDFCBANK.NS"}
                # 82,000 + 45,000 = 127,000
                assert filtered["total_market_value"] == pytest.approx(127000.0, abs=0.01)
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_empty_db_and_all_unpriced_honest_none(self, tmp_path: Path):
        engine, session_factory = await _make_temp_async_session(tmp_path)
        try:
            async with session_factory() as db:
                empty = await build_family_consolidated_view(db)
                assert empty["portfolio_count"] == 0
                assert empty["portfolios"] == []
                assert empty["consolidated_holdings"] == []
                assert empty["overlapping_tickers"] == []
                assert empty["sector_allocation"] == []
                assert empty["total_cost_basis"] is None
                assert empty["total_market_value"] is None
                assert empty["unrealized_pnl"] is None

                # Add a portfolio whose sole holding has neither last_price nor buy_price
                pf = await create_family_portfolio(db, "Parents")
                await add_family_position(
                    db, pf.id, "UNPRICED1", 25, buy_price=None, last_price=None, sector=None
                )
                await db.commit()

                unpriced_view = await build_family_consolidated_view(db)
                assert unpriced_view["portfolio_count"] == 1
                assert unpriced_view["total_market_value"] is None
                assert unpriced_view["total_cost_basis"] is None
                assert unpriced_view["unrealized_pnl"] is None
                assert unpriced_view["valuation_complete"] is False

                pf_row = unpriced_view["portfolios"][0]
                assert pf_row["total_market_value"] is None
                assert pf_row["total_cost_basis"] is None
                assert pf_row["unrealized_pnl"] is None
                assert pf_row["weight_in_family_pct"] is None

                holding = unpriced_view["consolidated_holdings"][0]
                assert holding["market_value"] is None
                assert holding["weighted_avg_cost"] is None
                assert holding["weight_pct"] is None
                assert holding["sector"] == "Unclassified"
        finally:
            await engine.dispose()

    def test_family_consolidated_http_endpoint(self, tmp_path: Path):
        import asyncio

        engine, session_factory = asyncio.run(_make_temp_async_session(tmp_path))

        async def _seed():
            async with session_factory() as db:
                return await _seed_three_family_portfolios(db)

        ids = asyncio.run(_seed())

        async def _override_db():
            async with session_factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = _override_db
        try:
            client = TestClient(app)

            resp = client.get("/api/v1/portfolio/family-consolidated")
            assert resp.status_code == 200
            body = resp.json()
            assert body["portfolio_count"] == 3
            assert body["overlapping_ticker_count"] == 3
            assert body["total_market_value"] == pytest.approx(259000.0, abs=0.01)

            # Filtered via comma-separated portfolio_ids query param
            resp_filtered = client.get(
                f"/api/v1/portfolio/family-consolidated?portfolio_ids={ids['self']},{ids['spouse']}"
            )
            assert resp_filtered.status_code == 200
            fbody = resp_filtered.json()
            assert fbody["portfolio_count"] == 2
            assert [p["name"] for p in fbody["portfolios"]] == ["Self", "Spouse"]

            # Invalid portfolio_ids returns 422
            resp_bad = client.get("/api/v1/portfolio/family-consolidated?portfolio_ids=abc")
            assert resp_bad.status_code == 422
        finally:
            app.dependency_overrides.pop(get_db_session, None)
            asyncio.run(engine.dispose())

    @pytest.mark.asyncio
    async def test_mixed_priced_overlapping_legs_and_priced_cost_pnl_pct(self, tmp_path: Path):
        engine, session_factory = await _make_temp_async_session(tmp_path)
        try:
            async with session_factory() as db:
                p1 = await create_family_portfolio(db, "Self")
                p2 = await create_family_portfolio(db, "Spouse")

                # Self: RELIANCE priced @ 2500 (cost 2000), PRIVCO unpriced (cost 500)
                await add_family_position(
                    db, p1.id, "RELIANCE.NS", 10, buy_price=2000.0, last_price=2500.0, sector="Energy"
                )
                await add_family_position(
                    db, p1.id, "PRIVCO", 10, buy_price=500.0, last_price=None, sector=None
                )
                # Spouse: RELIANCE unpriced (cost 2200) -> inherits known unit price 2500
                await add_family_position(
                    db, p2.id, "RELIANCE.NS", 10, buy_price=2200.0, last_price=None, sector="Energy"
                )
                await db.commit()

                view = await build_family_consolidated_view(db)
                assert view["total_market_value"] == pytest.approx(50_000.0, abs=0.01)
                # Family PnL = (25k-20k) + (25k-22k) = 8k over priced cost 42k (excludes PRIVCO 5k)
                assert view["unrealized_pnl"] == pytest.approx(8_000.0, abs=0.01)
                assert view["unrealized_pnl_pct"] == pytest.approx((8000.0 / 42000.0) * 100.0, abs=1e-3)

                pfs = {p["name"]: p for p in view["portfolios"]}
                assert pfs["Self"]["unrealized_pnl_pct"] == pytest.approx(25.0, abs=0.01)
                assert pfs["Spouse"]["total_market_value"] == pytest.approx(25_000.0, abs=0.01)
                assert pfs["Spouse"]["unrealized_pnl_pct"] == pytest.approx(
                    round((3000.0 / 22000.0) * 100.0, 2), abs=0.01
                )

                holdings = {h["ticker"]: h for h in view["consolidated_holdings"]}
                assert holdings["RELIANCE.NS"]["market_value"] == pytest.approx(50_000.0, abs=0.01)
                assert holdings["RELIANCE.NS"]["weight_pct"] == pytest.approx(100.0, abs=0.01)
                assert holdings["PRIVCO"]["market_value"] is None

                sectors = {s["sector"]: s for s in view["sector_allocation"]}
                assert sectors["Energy"]["market_value"] == pytest.approx(50_000.0, abs=0.01)
                assert sectors["Energy"]["weight_pct"] == pytest.approx(100.0, abs=0.01)
        finally:
            await engine.dispose()


class TestSQLiteMaintenanceOps:
    def test_run_sqlite_maintenance_on_wal_database(self, tmp_path: Path):
        db_path = tmp_path / "wal_ops.db"
        _create_wal_sqlite_db(db_path)

        report = run_sqlite_maintenance(db_path)
        assert report["integrity_ok"] is True
        assert report["quick_check_result"] == ["ok"]
        assert report["optimized"] is True
        assert report["db_size_bytes"] > 0
        assert report["wal_size_bytes"] >= 0
        assert report["wal_checkpoint"]["mode"] == "PASSIVE"
        assert report["wal_checkpoint"]["busy"] == 0
        assert isinstance(report["wal_checkpoint"]["log_frames"], int)
        assert isinstance(report["wal_checkpoint"]["checkpointed_frames"], int)

    def test_sqlite_optimize_http_endpoint(self, tmp_path: Path):
        db_path = tmp_path / "api_wal_ops.db"
        _create_wal_sqlite_db(db_path)

        svc = SQLiteBackupService(db_path=db_path, backup_dir=tmp_path / "backups")
        app.dependency_overrides[get_sqlite_backup_service] = lambda: svc
        try:
            client = TestClient(app)
            resp = client.post("/api/v1/data/ops/sqlite-optimize")
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["integrity_ok"] is True
            assert payload["optimized"] is True
            assert payload["quick_check_result"] == ["ok"]
            assert payload["wal_checkpoint"]["mode"] == "PASSIVE"
            assert payload["db_size_bytes"] > 0
        finally:
            app.dependency_overrides.pop(get_sqlite_backup_service, None)

    def test_sqlite_optimize_missing_db_returns_404(self, tmp_path: Path):
        missing = tmp_path / "nonexistent.db"
        svc = SQLiteBackupService(db_path=missing, backup_dir=tmp_path / "backups")
        app.dependency_overrides[get_sqlite_backup_service] = lambda: svc
        try:
            client = TestClient(app)
            resp = client.post("/api/v1/data/ops/sqlite-optimize")
            assert resp.status_code == 404
        finally:
            app.dependency_overrides.pop(get_sqlite_backup_service, None)
