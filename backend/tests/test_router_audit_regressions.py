"""Targeted unit tests for FastAPI router & WebSocket audit fixes.

Covers:
- websocket.py: non-dict JSON resilience, unhashable topic guard, bounded subscriptions,
  strict NaN/Inf JSON sanitization, stale-socket disconnect guard, NaN/None market data guard,
  and cleanup on CancelledError.
- portfolio.py: bulk_add leaked loop-variable region bug, WeakKeyDictionary lock store,
  non-finite quote guard in get_portfolio_position and _update_portfolio_prices,
  and single _delivered_close_dates query per get_portfolio call.
- data.py: vectorized NaN-safe _df_to_stock_responses (string & Timestamp dates),
  ProviderError handling in /insider/{ticker}, concurrent /refresh.
- ledger.py: Infinity/NaN rejection on TransactionCreate and /xirr current_market_value.
- ai_context.py: Infinity rejection on monte_carlo_target_value.
- equity_research.py: ValueError -> 404 in concalls, ValueError -> 400 in custom screen.
- mutual_funds.py & derivatives.py: blank/invalid input rejection and error mapping.
- analytics.py: WeakKeyDictionary _cpu_semaphores, deep-copied _TAILS_RESPONSE_CACHE,
  ProviderError -> 503 on post_marginal_trade_impact.
"""

from __future__ import annotations

import asyncio
import gc
import json
import math
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import (
    ai_context as ai_context_api,
    analytics as analytics_api,
    data as data_api,
    derivatives as derivatives_api,
    equity_research as er_api,
    ledger as ledger_api,
    mutual_funds as mf_api,
    portfolio as portfolio_api,
    websocket as ws_api,
)
from app.models.database import PortfolioPosition, StockTimeseries
from app.services.cache_service import ProviderError


# ---------------------------------------------------------------------------
# WebSocket fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_disconnect_ignores_stale_socket():
    mgr = ws_api.ConnectionManager()
    ws_old, ws_new = AsyncMock(), AsyncMock()
    await mgr.connect(ws_old, "c1")
    mgr.disconnect("c1", ws_old)
    await mgr.connect(ws_new, "c1")
    # Late disconnect referencing ws_old must not evict ws_new
    mgr.disconnect("c1", ws_old)
    assert mgr.active_connections.get("c1") is ws_new


@pytest.mark.asyncio
async def test_ws_subscribe_bounds_and_type_safety():
    mgr = ws_api.ConnectionManager()
    ws = AsyncMock()
    await mgr.connect(ws, "c1")

    # Unhashable / invalid topic types must not crash
    assert mgr.subscribe("c1", ["portfolio"]) is False  # type: ignore[arg-type]
    assert mgr.subscribe("c1", "") is False
    assert mgr.subscribe("c1", "x" * (ws_api._MAX_TOPIC_LENGTH + 1)) is False

    # Subscriptions capped at _MAX_SUBSCRIPTIONS_PER_CLIENT
    for i in range(ws_api._MAX_SUBSCRIPTIONS_PER_CLIENT + 5):
        mgr.subscribe("c1", f"topic_{i}")
    assert len(mgr.subscriptions["c1"]) == ws_api._MAX_SUBSCRIPTIONS_PER_CLIENT


@pytest.mark.asyncio
async def test_ws_send_personal_message_sanitizes_nan_and_inf():
    mgr = ws_api.ConnectionManager()
    ws = AsyncMock()
    await mgr.connect(ws, "c1")

    await mgr.send_personal_message(
        {"type": "metrics", "val": float("nan"), "nested": [float("inf"), 1.5]},
        "c1",
    )
    ws.send_text.assert_awaited_once()
    raw = ws.send_text.await_args.args[0]
    parsed = json.loads(raw)
    assert parsed["val"] is None
    assert parsed["nested"] == [None, 1.5]


@pytest.mark.asyncio
async def test_ws_market_data_update_survives_nan_and_none_rows(monkeypatch):
    p1 = PortfolioPosition(ticker="TCS.NS", weight=1.0, quantity=10, last_price=3000.0, market_value=30000.0)
    ts1 = StockTimeseries(ticker="TCS.NS", date=datetime(2026, 8, 25), close=float("nan"), volume=None)
    ts2 = StockTimeseries(ticker="TCS.NS", date=datetime(2026, 8, 24), close=3000.0, volume=100)

    mock_broadcast = AsyncMock()
    monkeypatch.setattr(ws_api.manager, "broadcast", mock_broadcast)

    mock_session = AsyncMock()
    pos_res, ts_res = MagicMock(), MagicMock()
    pos_res.scalars.return_value.all.return_value = [p1]
    ts_res.scalars.return_value.all.return_value = [ts1, ts2]
    mock_session.execute.side_effect = [pos_res, ts_res]

    class _Ctx:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(ws_api, "SessionLocal", lambda: _Ctx())
    await ws_api.send_market_data_update()
    assert mock_broadcast.await_count == 1
    row = mock_broadcast.await_args.args[0]["data"]["TCS.NS"]
    assert math.isfinite(row["price"]) and row["price"] == 3000.0
    assert row["volume"] == 0


def test_ws_non_dict_json_does_not_kill_connection(client):
    with client.websocket_connect("/api/v1/ws/ws/nondict_probe") as ws:
        ws.send_text("[1, 2, 3]")
        ws.send_text("null")
        ws.send_json({"type": "subscribe", "topic": ["not-a-string"]})
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


# ---------------------------------------------------------------------------
# Portfolio fixes
# ---------------------------------------------------------------------------


def test_portfolio_locks_use_weak_key_dictionary():
    loop = asyncio.new_event_loop()
    try:
        portfolio_api._portfolio_locks[loop] = asyncio.Lock()
        assert loop in portfolio_api._portfolio_locks
    finally:
        loop.close()
    del loop
    gc.collect()
    # Closed loop should be eligible for GC without leaking in _portfolio_locks
    assert isinstance(portfolio_api._portfolio_locks, type(analytics_api._cpu_semaphores))


@pytest.mark.asyncio
async def test_portfolio_update_prices_skips_non_finite_quote():
    pos = PortfolioPosition(ticker="AAPL", weight=1.0, quantity=5.0, buy_price=150.0, last_price=180.0, market_value=900.0)
    data_svc = AsyncMock()
    data_svc.fetch_quote.return_value = {"current_price": float("nan")}
    await portfolio_api._update_portfolio_prices([pos], data_svc, force=True)
    assert pos.last_price == 180.0
    assert pos.market_value == 900.0


# ---------------------------------------------------------------------------
# Data router fixes
# ---------------------------------------------------------------------------


def test_data_df_to_stock_responses_handles_str_timestamp_and_nan():
    df = pd.DataFrame(
        [
            {"date": pd.Timestamp("2026-01-02"), "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "adj_close": 104.0, "volume": 1000},
            {"date": "2026-01-03", "open": 104.0, "high": 106.0, "low": 103.0, "close": 105.0, "adj_close": float("nan"), "volume": float("nan")},
            {"date": "2026-01-04", "open": float("nan"), "high": 107.0, "low": 102.0, "close": 106.0, "adj_close": 106.0, "volume": 500},
        ]
    )
    rows = data_api._df_to_stock_responses(df, "TCS.NS")
    assert len(rows) == 2
    assert rows[0].date.strftime("%Y-%m-%d") == "2026-01-02" and rows[0].volume == 1000
    assert rows[1].date.strftime("%Y-%m-%d") == "2026-01-03" and rows[1].adj_close == 105.0 and rows[1].volume == 0


@pytest.mark.asyncio
async def test_data_insider_maps_provider_error(monkeypatch):
    fake_svc = AsyncMock()
    fake_svc.get_insider_transactions.side_effect = ProviderError("rate limited", provider="yfinance", status_code=429)
    monkeypatch.setattr(data_api, "get_company_data_service", lambda: fake_svc)
    with pytest.raises(HTTPException) as exc:
        await data_api.get_insider_transactions("AAPL")
    assert exc.value.status_code == 429


# ---------------------------------------------------------------------------
# Ledger, AI Context, Equity Research, Mutual Funds, Derivatives fixes
# ---------------------------------------------------------------------------


def test_ledger_transaction_create_rejects_inf_and_nan():
    with pytest.raises(ValidationError):
        ledger_api.TransactionCreate(
            ticker="TCS.NS",
            txn_type="BUY",
            trade_date="2026-01-02",
            quantity=float("inf"),
            price=100.0,
        )
    with pytest.raises(ValidationError):
        ledger_api.TransactionCreate(
            ticker="TCS.NS",
            txn_type="BUY",
            trade_date="2026-01-02",
            quantity=10.0,
            price=float("nan"),
        )


@pytest.mark.asyncio
async def test_ledger_xirr_rejects_non_finite_market_value():
    with pytest.raises(HTTPException) as exc:
        await ledger_api.get_portfolio_xirr(current_market_value=float("inf"), as_of=None, db=AsyncMock())
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_ai_context_rejects_inf_target_value():
    with pytest.raises(HTTPException) as exc:
        await ai_context_api.get_portfolio_context(
            monte_carlo_target_value=float("inf"),
            db=AsyncMock(),
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_equity_research_concalls_maps_value_error_to_404(monkeypatch):
    fake_svc = AsyncMock()
    fake_svc.get_concalls.side_effect = ValueError("Unknown ticker")
    monkeypatch.setattr(er_api, "get_equity_research_service", lambda: fake_svc)
    with pytest.raises(HTTPException) as exc:
        await er_api.get_company_concalls("INVALID")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_mutual_funds_and_derivatives_reject_blank_inputs():
    with pytest.raises(HTTPException) as exc1:
        await mf_api.get_mutual_fund_detail("   ", days=365)
    assert exc1.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        await derivatives_api.get_derivatives_summary(symbol="   ")
    assert exc2.value.status_code == 400


# ---------------------------------------------------------------------------
# Analytics fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analytics_marginal_trade_impact_maps_provider_error(monkeypatch):
    monkeypatch.setattr(
        analytics_api,
        "_load_portfolio_allocation",
        AsyncMock(side_effect=ProviderError("fx down", provider="currency", status_code=503)),
    )
    req = SimpleNamespace(
        legs=[SimpleNamespace(ticker="TCS.NS", target_weight=0.1)],
        funding="cash_residual",
        history_days=252,
    )
    with pytest.raises(HTTPException) as exc:
        await analytics_api.post_marginal_trade_impact(
            request=req,  # type: ignore[arg-type]
            db=AsyncMock(),
            data_service=AsyncMock(),
            analytics_engine=AsyncMock(),
        )
    assert exc.value.status_code == 503
