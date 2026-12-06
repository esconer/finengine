"""Tests for W5B-BENCH-HEALTH: TRI benchmark default + Portfolio Health Brief API."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import bfinance.lake
import main as main_module
from app.db.database import Base, get_db_session
from app.models.database import PortfolioPosition
from app.services.benchmark_service import (
    BENCHMARK_BASIS_ATTR,
    BENCHMARK_BASIS_PRICE,
    BENCHMARK_BASIS_TRI,
    BENCHMARK_DISCLOSURE_ATTR,
    BENCHMARK_PRICE_COLUMN_ATTR,
    BENCHMARK_RETURN_BASIS,
    BENCHMARK_RETURN_BASIS_ATTR,
    BenchmarkService,
)
from app.services.health_brief_service import build_portfolio_health_brief


def _price_frame(rows: int = 80, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-02", periods=rows)
    level = 23500.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.008, rows)))
    return pd.DataFrame({"date": dates, "adj_close": level, "close": level})


def _tri_series(rows: int = 80, seed: int = 11, recent: bool = False) -> pd.Series:
    rng = np.random.default_rng(seed)
    dates = (
        pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=rows)
        if recent
        else pd.bdate_range("2025-01-02", periods=rows)
    )
    rets = rng.normal(0.0006, 0.008, rows)
    return pd.Series(rets, index=dates, name="NIFTY 50 TRI")


def _stubbed_benchmark_service(monkeypatch, frame: pd.DataFrame) -> BenchmarkService:
    svc = BenchmarkService(db_session=Mock())

    async def fake_ensure(days=756, start=None, end=None):
        return frame

    monkeypatch.setattr(svc, "ensure_history", fake_ensure)
    return svc


@pytest_asyncio.fixture
async def isolated_db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


class TestTriBenchmarking:
    async def test_tri_default_loads_from_bfinance_lake_via_to_thread(self, monkeypatch):
        expected_tri = _tri_series()
        captured_kwargs: dict = {}

        def fake_benchmark_returns(index="NIFTY 50", *, basis="tri", start=None, end=None):
            captured_kwargs.update(index=index, basis=basis, start=start, end=end)
            return expected_tri

        monkeypatch.setattr(bfinance.lake, "benchmark_returns", fake_benchmark_returns)
        svc = _stubbed_benchmark_service(monkeypatch, _price_frame())

        returns = await svc.get_returns(start="2025-01-02", end="2025-05-01")
        assert returns is not None
        assert len(returns) == len(expected_tri)
        assert returns.name == "benchmark"
        assert captured_kwargs["index"] == "NIFTY 50"
        assert captured_kwargs["basis"] == "tri"
        assert returns.attrs[BENCHMARK_BASIS_ATTR] == BENCHMARK_BASIS_TRI
        assert returns.attrs[BENCHMARK_RETURN_BASIS_ATTR] == BENCHMARK_BASIS_TRI
        assert "dividend" in str(returns.attrs.get(BENCHMARK_DISCLOSURE_ATTR, "")).lower()

    async def test_tri_fallback_on_value_error_discloses_price_only_honestly(self, monkeypatch):
        def failing_tri(*args, **kwargs):
            raise ValueError("NIFTY 50 TRI table missing in local lake")

        monkeypatch.setattr(bfinance.lake, "benchmark_returns", failing_tri)
        frame = _price_frame()
        svc = _stubbed_benchmark_service(monkeypatch, frame)

        returns = await svc.get_returns(start="2025-01-02", end="2025-05-01", basis="tri")
        assert returns is not None
        assert returns.attrs[BENCHMARK_BASIS_ATTR] == BENCHMARK_BASIS_PRICE
        assert returns.attrs[BENCHMARK_RETURN_BASIS_ATTR] == BENCHMARK_RETURN_BASIS
        assert returns.attrs[BENCHMARK_PRICE_COLUMN_ATTR] == "adj_close"
        disclosure = str(returns.attrs.get(BENCHMARK_DISCLOSURE_ATTR, "")).lower()
        assert "dividend" in disclosure
        assert "not reinvested" in disclosure or "excluded" in disclosure

    async def test_tri_fallback_on_empty_series_discloses_price_only(self, monkeypatch):
        monkeypatch.setattr(
            bfinance.lake,
            "benchmark_returns",
            lambda *args, **kwargs: pd.Series(dtype=float),
        )
        svc = _stubbed_benchmark_service(monkeypatch, _price_frame())

        returns = await svc.get_returns(start="2025-01-02", end="2025-05-01")
        assert returns is not None
        assert returns.attrs[BENCHMARK_BASIS_ATTR] == BENCHMARK_BASIS_PRICE
        assert returns.attrs[BENCHMARK_RETURN_BASIS_ATTR] == BENCHMARK_RETURN_BASIS

    async def test_explicit_price_basis_skips_lake_tri(self, monkeypatch):
        called = False

        def should_not_be_called(*args, **kwargs):
            nonlocal called
            called = True
            return _tri_series()

        monkeypatch.setattr(bfinance.lake, "benchmark_returns", should_not_be_called)
        svc = _stubbed_benchmark_service(monkeypatch, _price_frame())

        returns = await svc.get_returns(start="2025-01-02", end="2025-05-01", basis="price")
        assert called is False
        assert returns is not None
        assert returns.attrs[BENCHMARK_BASIS_ATTR] == BENCHMARK_BASIS_PRICE
        assert returns.attrs[BENCHMARK_RETURN_BASIS_ATTR] == BENCHMARK_RETURN_BASIS

    async def test_invalid_basis_raises_value_error(self, monkeypatch):
        svc = _stubbed_benchmark_service(monkeypatch, _price_frame())
        with pytest.raises(ValueError, match="basis"):
            await svc.get_returns(start="2025-01-02", end="2025-05-01", basis="invalid")


class TestPortfolioHealthBriefService:
    async def test_empty_portfolio_returns_onboarding_info_item(
        self, isolated_db_session, monkeypatch
    ):
        monkeypatch.setattr(
            bfinance.lake,
            "benchmark_returns",
            lambda *args, **kwargs: _tri_series(rows=20, recent=True),
        )
        brief = await build_portfolio_health_brief(isolated_db_session)

        assert brief["holdings_count"] == 0
        assert brief["portfolio_value_inr"] == 0.0
        assert brief["benchmark_basis"] == BENCHMARK_BASIS_TRI
        datetime.fromisoformat(brief["as_of"].replace("Z", "+00:00"))
        assert len(brief["items"]) == 1
        item = brief["items"][0]
        assert item["severity"] == "info"
        assert item["action_route"] == "/portfolio/manage"

    async def test_concentrated_unpriced_small_portfolio_alerts_and_sorting(
        self, isolated_db_session, monkeypatch
    ):
        monkeypatch.setattr(
            bfinance.lake,
            "benchmark_returns",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("lake offline")),
        )

        positions = [
            PortfolioPosition(
                ticker="RELIANCE.NS",
                weight=0.50,
                quantity=100.0,
                buy_price=2400.0,
                last_price=2500.0,
                market_value=250000.0,
                sector="Energy",
                industry="Oil & Gas",
            ),
            PortfolioPosition(
                ticker="ONGC.NS",
                weight=0.30,
                quantity=500.0,
                buy_price=250.0,
                last_price=300.0,
                market_value=150000.0,
                sector="Energy",
                industry="Oil & Gas",
            ),
            PortfolioPosition(
                ticker="UNPRICED.NS",
                weight=0.20,
                quantity=50.0,
                buy_price=100.0,
                last_price=0.0,
                market_value=0.0,
                sector="Unknown",
                industry="Unknown",
            ),
        ]
        isolated_db_session.add_all(positions)
        await isolated_db_session.commit()

        brief = await build_portfolio_health_brief(isolated_db_session)

        assert brief["holdings_count"] == 3
        assert brief["portfolio_value_inr"] == pytest.approx(400000.0)
        assert brief["benchmark_basis"] == BENCHMARK_BASIS_PRICE
        items = brief["items"]
        assert 3 <= len(items) <= 5

        severity_rank = {"high": 0, "medium": 1, "info": 2}
        ranks = [severity_rank[it["severity"]] for it in items]
        assert ranks == sorted(ranks), f"Items not sorted by severity: {[it['severity'] for it in items]}"

        routes = {it["action_route"] for it in items}
        assert "/dashboard/concentration" in routes
        assert "/dashboard/optimize" in routes
        assert "/portfolio/manage" in routes
        assert "/dashboard/settings" in routes

        required_keys = {
            "id",
            "severity",
            "category",
            "title",
            "detail",
            "metric_value",
            "impact_inr",
            "action_label",
            "action_route",
        }
        for item in items:
            assert required_keys.issubset(item.keys())

    async def test_healthy_diversified_portfolio_returns_3_to_5_items_with_tri(
        self, isolated_db_session, monkeypatch
    ):
        monkeypatch.setattr(
            bfinance.lake,
            "benchmark_returns",
            lambda *args, **kwargs: _tri_series(rows=20, recent=True),
        )

        sectors = [
            "Financial Services",
            "Information Technology",
            "Healthcare",
            "Consumer Defensive",
            "Industrials",
            "Energy",
            "Materials",
            "Utilities",
        ]
        positions = [
            PortfolioPosition(
                ticker=f"STK{i}.NS",
                weight=1.0 / len(sectors),
                quantity=10.0,
                buy_price=1000.0,
                last_price=1000.0,
                market_value=10000.0,
                sector=sector,
                industry=sector,
            )
            for i, sector in enumerate(sectors)
        ]
        isolated_db_session.add_all(positions)
        await isolated_db_session.commit()

        brief = await build_portfolio_health_brief(isolated_db_session)
        assert brief["holdings_count"] == 8
        assert brief["portfolio_value_inr"] == pytest.approx(80000.0)
        assert brief["benchmark_basis"] == BENCHMARK_BASIS_TRI
        assert 3 <= len(brief["items"]) <= 5
        assert all(it["severity"] == "info" for it in brief["items"])


class TestHealthBriefEndpoint:
    def test_get_portfolio_health_brief_http_200_contract(self, monkeypatch):
        monkeypatch.setattr(
            bfinance.lake,
            "benchmark_returns",
            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("no local tri")),
        )

        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        async def _override_db():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            session_factory = async_sessionmaker(
                engine, class_=AsyncSession, expire_on_commit=False
            )
            async with session_factory() as session:
                yield session

        app = main_module.app
        app.dependency_overrides[get_db_session] = _override_db
        try:
            with TestClient(app) as client:
                resp = client.get("/api/v1/portfolio/health-brief")
                assert resp.status_code == 200
                payload = resp.json()
                assert set(payload.keys()) == {
                    "as_of",
                    "portfolio_value_inr",
                    "holdings_count",
                    "benchmark_basis",
                    "items",
                }
                assert payload["holdings_count"] == 0
                assert payload["portfolio_value_inr"] == 0.0
                assert payload["benchmark_basis"] == BENCHMARK_BASIS_PRICE
                assert len(payload["items"]) == 1
                assert payload["items"][0]["action_route"] == "/portfolio/manage"
        finally:
            app.dependency_overrides.pop(get_db_session, None)
