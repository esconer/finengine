"""Targeted unit tests for core infrastructure, DB, models, schemas, and utils audit."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.db.database as db_mod
import main as main_mod
from app.config import Settings
from app.models.database import (
    AnalyticsCache,
    NSEInstitutionalFlow,
    StockTimeseries,
)
from app.models.ledger import PortfolioTransaction, RealizedLotDisposal
from app.models.schemas import (
    CustomScreenRequest,
    PortfolioPositionBase,
    PortfolioPositionUpdate,
    VolatilitySizingRequest,
)
from app.utils.allocations import (
    build_sizing_basis,
    build_trade_instructions,
    normalize_rebalance_weights,
    resolve_notional_floor,
)
from app.utils.holdings import (
    holding_window_detail,
    implied_start_from_price,
    portfolio_regime_summary,
    position_history_note,
)
from app.utils.logger import setup_logger


# ---------------------------------------------------------------------------
# 1. Database & SQLite concurrency + ORM indexes
# ---------------------------------------------------------------------------


def test_set_sqlite_pragma_sets_busy_timeout_first_and_closes_cursor():
    executed: list[str] = []
    closed = False

    class _FakeCursor:
        def execute(self, sql: str):
            executed.append(sql)

        def close(self):
            nonlocal closed
            closed = True

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

    db_mod.set_sqlite_pragma(_FakeConn(), None)
    assert closed is True
    assert executed[0] == "PRAGMA busy_timeout=30000"
    assert "PRAGMA foreign_keys=ON" in executed
    assert "PRAGMA journal_mode=WAL" in executed
    assert "PRAGMA synchronous=NORMAL" in executed
    assert executed.index("PRAGMA busy_timeout=30000") < executed.index("PRAGMA journal_mode=WAL")


@pytest.mark.asyncio
async def test_get_db_session_rolls_back_on_cancelled_error(monkeypatch):
    mock_session = AsyncMock(spec=AsyncSession)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_session
    mock_cm.__aexit__.return_value = False
    monkeypatch.setattr(db_mod, "SessionLocal", lambda: mock_cm)

    gen = db_mod.get_db_session()
    yielded = await gen.__anext__()
    assert yielded is mock_session

    with pytest.raises(asyncio.CancelledError):
        await gen.athrow(asyncio.CancelledError())

    mock_session.rollback.assert_awaited_once()
    mock_session.close.assert_awaited_once()


def test_orm_models_define_hot_query_indexes():
    assert StockTimeseries.__table__.c.position_id.index is True
    assert AnalyticsCache.__table__.c.expires_at.index is True

    flow_indexes = {idx.name: [c.name for c in idx.columns] for idx in NSEInstitutionalFlow.__table__.indexes}
    assert flow_indexes.get("ix_flow_category_date") == ["category", "date"]

    txn_indexes = {idx.name: [c.name for c in idx.columns] for idx in PortfolioTransaction.__table__.indexes}
    assert txn_indexes.get("ix_portfolio_transactions_position_date") == ["position_id", "trade_date"]

    disp_indexes = {idx.name: [c.name for c in idx.columns] for idx in RealizedLotDisposal.__table__.indexes}
    assert disp_indexes.get("ix_realized_lot_disposals_term_date") == ["term_class", "disposal_date"]


@pytest.mark.asyncio
async def test_sqlite_pragmas_effective_on_real_file_db(tmp_path):
    db_file = tmp_path / "pragma_test.db"
    eng = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        connect_args={"timeout": 30},
    )
    from sqlalchemy import event

    @event.listens_for(eng.sync_engine, "connect")
    def _apply(dbapi_conn, conn_record):
        db_mod.set_sqlite_pragma(dbapi_conn, conn_record)

    try:
        async with eng.connect() as conn:
            bt = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
            fk = (await conn.execute(text("PRAGMA foreign_keys"))).scalar()
            jm = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            sync = (await conn.execute(text("PRAGMA synchronous"))).scalar()
        assert bt == 30000
        assert fk == 1
        assert str(jm).lower() == "wal"
        assert sync == 1  # NORMAL == 1 in SQLite
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# 2. App lifecycle, middleware, SafeJSONResponse, config
# ---------------------------------------------------------------------------


def test_config_normalizes_environment_and_validates_bounds(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "  Production ")
    s = Settings(_env_file=None)
    assert s.environment == "production"

    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_port=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_port=70000)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, yfinance_timeout=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk_free_rate=float("nan"))
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk_free_rate=float("inf"))


def test_safe_json_response_degrades_nan_and_inf_to_null():
    payload = {
        "ok": 1.25,
        "nan_val": float("nan"),
        "pos_inf": float("inf"),
        "neg_inf": float("-inf"),
        "nested": [{"x": float("nan"), "y": 42}],
    }
    resp = main_mod.SafeJSONResponse(content=payload)
    assert isinstance(resp, JSONResponse)
    parsed = json.loads(resp.body.decode("utf-8"))
    assert parsed == {
        "ok": 1.25,
        "nan_val": None,
        "pos_inf": None,
        "neg_inf": None,
        "nested": [{"x": None, "y": 42}],
    }


def test_exception_handling_preserves_http_and_validation_errors():
    test_app = FastAPI(default_response_class=main_mod.SafeJSONResponse)
    test_app.add_middleware(main_mod.SecurityHeadersMiddleware)
    test_app.add_exception_handler(Exception, main_mod.global_exception_handler)

    @test_app.get("/http-err")
    async def _http_err():
        raise HTTPException(status_code=404, detail="Not here")

    @test_app.get("/val-err/{num}")
    async def _val_err(num: int):
        return {"num": num}

    @test_app.get("/nan-val")
    async def _nan_val():
        return {"value": float("nan"), "inf": float("inf")}

    @test_app.get("/boom")
    async def _boom():
        raise RuntimeError("secret_internal_token_xyz")

    with TestClient(test_app, raise_server_exceptions=False) as client:
        r_404 = client.get("/http-err")
        assert r_404.status_code == 404
        assert r_404.json() == {"detail": "Not here"}

        r_422 = client.get("/val-err/not-an-int")
        assert r_422.status_code == 422

        r_nan = client.get("/nan-val")
        assert r_nan.status_code == 200
        assert r_nan.json() == {"value": None, "inf": None}
        assert "X-Content-Type-Options" in r_nan.headers
        assert "X-Response-Time" in r_nan.headers
        # Plain HTTP in dev should not emit HSTS
        assert "Strict-Transport-Security" not in r_nan.headers

        r_500 = client.get("/boom")
        assert r_500.status_code == 500
        assert "secret_internal_token_xyz" not in r_500.text
        assert r_500.json()["error"] == "Internal server error"


@pytest.mark.asyncio
async def test_lifespan_always_closes_db_connections_even_on_task_error(monkeypatch):
    init_mock = AsyncMock()
    close_mock = AsyncMock()
    monkeypatch.setattr(main_mod, "init_db", init_mock)
    monkeypatch.setattr(main_mod, "close_db_connections", close_mock)

    async def _failing_task():
        raise RuntimeError("unexpected shutdown failure")

    task = asyncio.create_task(_failing_task())
    await asyncio.sleep(0)  # let task fail; replace with a non-done mock task that raises on await

    class _BadTask:
        def done(self):
            return False

        def cancel(self):
            return True

        def __await__(self):
            async def _raise():
                raise RuntimeError("boom during task await")
            return _raise().__await__()

    monkeypatch.setattr(main_mod.websocket, "update_task", _BadTask())
    with pytest.raises(RuntimeError, match="boom during task await"):
        async with main_mod.lifespan(main_mod.app):
            pass
    close_mock.assert_awaited_once()
    # Clean up the earlier dummy task reference
    with pytest.raises(RuntimeError):
        await task


def test_ledger_routes_precede_portfolio_ticker_wildcard():
    routers = [getattr(route, "original_router", None) for route in main_mod.app.routes]
    ledger_idx = routers.index(main_mod.ledger.router)
    portfolio_idx = routers.index(main_mod.portfolio.router)
    assert ledger_idx < portfolio_idx


# ---------------------------------------------------------------------------
# 3. Schemas & utils edge cases
# ---------------------------------------------------------------------------


def test_schemas_reject_nan_inf_and_invalid_bounds():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            PortfolioPositionBase(ticker="AAPL", weight=bad, quantity=10, buy_price=100)
        with pytest.raises(ValidationError):
            PortfolioPositionBase(ticker="AAPL", weight=0.5, quantity=bad, buy_price=100)
        with pytest.raises(ValidationError):
            PortfolioPositionBase(ticker="AAPL", weight=0.5, quantity=10, buy_price=bad)
        with pytest.raises(ValidationError):
            PortfolioPositionUpdate(weight=bad)
        with pytest.raises(ValidationError):
            VolatilitySizingRequest(target_volatility=bad)
        with pytest.raises(ValidationError):
            CustomScreenRequest(min_mcap_cr=bad)

    with pytest.raises(ValidationError):
        VolatilitySizingRequest(target_volatility=0.0)
    with pytest.raises(ValidationError):
        VolatilitySizingRequest(target_volatility=-0.1)


def test_allocations_edge_cases():
    # Custom tolerance propagated to normalization_block
    res = normalize_rebalance_weights({"AAPL": 0.5005, "MSFT": 0.5}, tolerance=1e-2)
    assert res["execution_eligible"] is True
    assert res["rejection"] is None
    assert res["normalization_mode"] == "fully_funded"

    # NaN/Inf override in resolve_notional_floor degrades safely to 0.0
    assert resolve_notional_floor(100_000.0, override=float("nan")) == 0.0
    assert resolve_notional_floor(100_000.0, override=float("inf")) == 0.0

    # Duplicate tickers in build_sizing_basis do not raise ValueError
    idx = pd.date_range("2026-01-01", periods=3, freq="D")
    df = pd.DataFrame({"AAPL": [np.nan, np.nan, np.nan]}, index=idx)
    basis = build_sizing_basis(df, ["AAPL", "AAPL"])
    assert basis["sizing_price_provenance"] == "unavailable"
    assert basis["unpriced_tickers"] == ["AAPL"]

    # Sub-paisa price reconciliation: tolerance_breach_tickers aligns with reconciled
    out = build_trade_instructions(
        {"PENNY": 0.01},
        {"PENNY": 0.004},
        portfolio_value=1.0,
    )
    assert out["reconciliation"]["reconciled"] is True
    assert out["reconciliation"]["tolerance_breach_tickers"] == []


def test_holdings_edge_cases():
    idx = pd.date_range("2026-01-01", periods=10, freq="D", tz="UTC")
    series = pd.Series([100.0 + i for i in range(10)], index=idx)

    # NaN / Inf buy_price rejected cleanly
    assert implied_start_from_price(series, float("nan"), "2026-01-08") is None
    assert implied_start_from_price(series, float("inf"), "2026-01-08") is None

    # TZ-aware added_on ISO string works instead of raising TypeError
    assert implied_start_from_price(series, 102.0, "2026-01-08T00:00:00+00:00", tolerance=0.001) == "2026-01-03"

    # TZ-aware effective start in holding_window_detail does not drop series
    masked, _, _ = holding_window_detail(
        {"AAPL": series},
        {"AAPL": {"added_on": "2026-01-05T00:00:00Z", "buy_price": None}},
    )
    assert "AAPL" in masked
    assert len(masked["AAPL"]) == 6

    # declared_limited=False must NOT append limited-history warning
    note_false = position_history_note("AAPL", return_observations=40, declared_limited=False)
    assert "limited exchange history" not in note_false
    note_true = position_history_note("AAPL", return_observations=40, declared_limited=True)
    assert "limited exchange history" in note_true

    # portfolio_regime_summary drops inf/-inf and returns finite values
    rets = pd.Series([0.01] * 35 + [np.inf, -np.inf, np.nan])
    summary = portfolio_regime_summary(rets)
    assert summary["days"] == 35
    assert math.isfinite(summary["total_ret"])
    assert summary["ann_ret"] is not None and math.isfinite(summary["ann_ret"])
    assert summary["ann_vol"] is not None and math.isfinite(summary["ann_vol"])


def test_setup_logger_no_duplicate_handlers_and_updates_level():
    name = "test.core_infra_audit.logger_dedup"
    lg = logging.getLogger(name)
    lg.handlers.clear()

    l1 = setup_logger(name, level="WARNING")
    assert l1.level == logging.WARNING
    assert len(l1.handlers) == 1
    assert l1.handlers[0].level == logging.WARNING

    l2 = setup_logger(name, level="DEBUG")
    assert l2 is l1
    assert len(l2.handlers) == 1
    assert l2.level == logging.DEBUG
    assert l2.handlers[0].level == logging.DEBUG
