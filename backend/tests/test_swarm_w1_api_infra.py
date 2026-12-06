"""Comprehensive unit & regression tests for W1-API-INFRA fixes."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import math
import sqlite3
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import derivatives as derivatives_api
from app.api import filings_alerts as filings_alerts_api
from app.api import ledger as ledger_api
from app.api import websocket as ws_api
from app.api.analytics_routes import cointegration_routes
from app.api.analytics_routes import factor_regime as factor_regime_api
from app.api.analytics_routes import risk_contribution as risk_contribution_api
from app.core.observability import metrics_registry
from app.db import database as db_mod
from app.db.migrations import (
    SQLiteMigration,
    SQLiteMigrationRunner,
    resolve_sqlite_path_from_url,
)
from app.models.database import AppSetting, PortfolioPosition
from app.services.broker_ws_adapter import (
    KiteTickAdapter,
    _WS_MAX_MESSAGE_BYTES,
    _WS_PING_INTERVAL_SECONDS,
    _WS_PING_TIMEOUT_SECONDS,
)
from app.services.cache_service import (
    CacheService,
    advance_cache_generation,
    clear_service_memos,
    invalidate_runtime_config_cache,
)
from app.services.filings_alerts_service import FilingsAlertsService
from app.services.lake_scheduler import LakeRefreshScheduler
from app.services.sqlite_backup_service import SQLiteBackupService
from app.utils.logger import SecretRedactingFilter, redact_secrets, setup_logger


# ---------------------------------------------------------------------------
# 1. ledger.py: XIRR FX conversion, NaN/Inf grandfathering_fmv, CSV cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_default_market_value_converts_non_inr_to_inr(test_db):
    test_db.add_all(
        [
            PortfolioPosition(
                ticker="RELIANCE.NS",
                weight=0.5,
                quantity=10.0,
                buy_price=2500.0,
                last_price=3000.0,
                market_value=30000.0,
                region="IN",
            ),
            PortfolioPosition(
                ticker="AAPL",
                weight=0.5,
                quantity=2.0,
                buy_price=150.0,
                last_price=200.0,
                market_value=400.0,
                region="US",
            ),
        ]
    )
    await test_db.commit()

    fake_fx = MagicMock()
    fake_fx.get_exchange_rate = AsyncMock(return_value=85.0)
    with patch.object(ledger_api, "get_currency_service", return_value=fake_fx):
        total_inr = await ledger_api._default_market_value_from_positions(test_db)

    # 10 * 3000 INR + 2 * 200 USD * 85 INR/USD = 30,000 + 34,000 = 64,000 INR
    assert total_inr == pytest.approx(64000.0)
    fake_fx.get_exchange_rate.assert_awaited_once_with("USD", "INR")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_json",
    [
        '{"RELIANCE.NS": NaN}',
        '{"RELIANCE.NS": Infinity}',
        '{"RELIANCE.NS": -Infinity}',
    ],
)
async def test_ledger_tax_report_rejects_non_finite_grandfathering_fmv(test_db, bad_json):
    with pytest.raises(HTTPException) as exc_info:
        await ledger_api.get_indian_tax_report(
            portfolio_id="default",
            financial_year="FY2024-25",
            grandfathering_fmv=bad_json,
            db=test_db,
        )
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_ledger_import_csv_enforces_size_cap_413(test_db):
    mini_app = FastAPI()
    mini_app.include_router(ledger_api.router, prefix="/api/v1/ledger")
    mini_app.dependency_overrides[ledger_api.get_db_session] = lambda: test_db

    with patch.object(ledger_api, "_MAX_CSV_UPLOAD_BYTES", 64):
        client = TestClient(mini_app)
        oversized_raw = b"ticker,date,qty\n" + (b"A" * 100)
        res_raw = client.post(
            "/api/v1/ledger/portfolios/default/import-csv",
            content=oversized_raw,
            headers={"content-type": "text/csv"},
        )
        assert res_raw.status_code == 413

        res_mp = client.post(
            "/api/v1/ledger/portfolios/default/import-csv",
            files={"file": ("trades.csv", oversized_raw, "text/csv")},
        )
        assert res_mp.status_code == 413


# ---------------------------------------------------------------------------
# 2. factor_regime.py: Monte Carlo active_currencies from requested ticker_list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monte_carlo_custom_tickers_ignore_unrelated_db_currencies(test_db):
    # DB has mixed currencies (INR + USD), but request asks only for INR tickers.
    test_db.add_all(
        [
            PortfolioPosition(
                ticker="RELIANCE.NS",
                weight=0.5,
                quantity=10.0,
                buy_price=2500.0,
                last_price=2600.0,
                market_value=26000.0,
                region="IN",
            ),
            PortfolioPosition(
                ticker="AAPL",
                weight=0.5,
                quantity=5.0,
                buy_price=180.0,
                last_price=200.0,
                market_value=1000.0,
                region="US",
            ),
        ]
    )
    await test_db.commit()

    dates = pd.bdate_range("2025-01-01", periods=80)
    rng = np.random.default_rng(7)
    ret_df = pd.DataFrame(
        {
            "RELIANCE.NS": rng.normal(0.0005, 0.012, len(dates)),
            "TCS.NS": rng.normal(0.0004, 0.010, len(dates)),
        },
        index=dates,
    )
    port_ret = ret_df.mean(axis=1)

    with (
        patch.object(
            factor_regime_api._core,
            "_build_wide_returns",
            new=AsyncMock(
                return_value=(ret_df, port_ret, {"model_used_tickers": ["RELIANCE.NS", "TCS.NS"]})
            ),
        ),
        patch.object(
            factor_regime_api._core,
            "simulate_goal",
            return_value={"goal_probability": 0.72, "median_terminal_value": 150000.0},
        ),
    ):
        body = factor_regime_api.MonteCarloRequest(
            target_value=150000.0,
            horizon_years=5,
            initial_value=100000.0,
            tickers=["RELIANCE.NS", "TCS.NS"],
            num_paths=200,
            seed=42,
        )
        res = await factor_regime_api.run_monte_carlo(
            body=body,
            tickers=None,
            db=test_db,
            data_service=MagicMock(),
        )

    assert res["currency"] == "INR"
    assert res["returns_currency"] == "INR"

    # Mixed custom tickers must still be rejected with 422.
    mixed_body = factor_regime_api.MonteCarloRequest(
        target_value=150000.0,
        horizon_years=5,
        initial_value=100000.0,
        tickers=["RELIANCE.NS", "AAPL"],
        num_paths=200,
        seed=42,
    )
    with pytest.raises(HTTPException) as exc_info:
        await factor_regime_api.run_monte_carlo(
            body=mixed_body,
            tickers=None,
            db=test_db,
            data_service=MagicMock(),
        )
    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# 3. risk_contribution.py: ValueError -> 422 and Euler CVaR tail alignment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_risk_contribution_returns_422_on_build_wide_returns_value_error(test_db):
    with (
        patch.object(
            risk_contribution_api._core,
            "resolve_allocation",
            new=AsyncMock(return_value=(["A.NS", "B.NS"], {"A.NS": 0.5, "B.NS": 0.5})),
        ),
        patch.object(
            risk_contribution_api._core,
            "resolve_holdings",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            risk_contribution_api._core,
            "_build_wide_returns",
            new=AsyncMock(side_effect=ValueError("no overlapping history")),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await risk_contribution_api.get_risk_contribution(
                tickers="A.NS,B.NS",
                db=test_db,
                data_service=MagicMock(),
            )
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_risk_contribution_cvar_euler_contributions_sum_to_portfolio_cvar(test_db):
    dates = pd.bdate_range("2025-01-01", periods=60)
    rng = np.random.default_rng(123)
    a_ret = pd.Series(rng.normal(0.0005, 0.01, len(dates)), index=dates)
    b_ret = pd.Series(rng.normal(0.0002, 0.015, len(dates)), index=dates)

    # Inject 3 clear tail days where B.NS is NaN on one tail day to verify aligned averaging
    a_ret.iloc[5] = -0.08
    b_ret.iloc[5] = np.nan
    a_ret.iloc[15] = -0.06
    b_ret.iloc[15] = -0.09
    a_ret.iloc[25] = -0.07
    b_ret.iloc[25] = -0.05

    returns_df = pd.DataFrame({"A.NS": a_ret, "B.NS": b_ret}, index=dates)
    weights = {"A.NS": 0.6, "B.NS": 0.4}
    weight_s = pd.Series(weights)
    active_w = returns_df.notna().mul(weight_s, axis=1).sum(axis=1)
    port_ret = returns_df.mul(weight_s, axis=1).sum(axis=1) / active_w

    with (
        patch.object(
            risk_contribution_api._core,
            "resolve_allocation",
            new=AsyncMock(return_value=(["A.NS", "B.NS"], weights)),
        ),
        patch.object(
            risk_contribution_api._core,
            "resolve_holdings",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            risk_contribution_api._core,
            "_build_wide_returns",
            new=AsyncMock(return_value=(returns_df, port_ret, {})),
        ),
        patch.object(
            risk_contribution_api._core,
            "holding_provenance",
            new=AsyncMock(
                return_value={"start": None, "detail": {}, "evidence_window": None}
            ),
        ),
    ):
        res = await risk_contribution_api.get_risk_contribution(
            tickers="A.NS,B.NS",
            db=test_db,
            data_service=MagicMock(),
        )

    cvar_rc = res["positions"]["cvar_tail"]
    assert set(cvar_rc.keys()) == {"A.NS", "B.NS"}
    assert sum(cvar_rc.values()) == pytest.approx(1.0, abs=1e-4)

    # Verify exact Euler decomposition against portfolio_cvar_95_daily
    var_95 = float(np.percentile(port_ret, 5))
    tail_dates = port_ret.index[port_ret <= var_95]
    tail_df = returns_df.reindex(tail_dates)
    tail_aw = tail_df.notna().mul(weight_s, axis=1).sum(axis=1)
    expected_a = float((tail_df["A.NS"] * 0.6 / tail_aw).fillna(0.0).mean())
    expected_b = float((tail_df["B.NS"] * 0.4 / tail_aw).fillna(0.0).mean())
    assert expected_a + expected_b == pytest.approx(res["portfolio_cvar_95_daily"], abs=1e-5)
    assert cvar_rc["A.NS"] == pytest.approx(-expected_a / (-(expected_a + expected_b)), abs=1e-5)
    assert cvar_rc["B.NS"] == pytest.approx(-expected_b / (-(expected_a + expected_b)), abs=1e-5)


# ---------------------------------------------------------------------------
# 4. cointegration_routes.py: _PairsDisclosure hoisted to module scope
# ---------------------------------------------------------------------------


def test_cointegration_pairs_disclosure_is_module_scoped():
    cls = getattr(cointegration_routes, "_PairsDisclosure", None)
    assert cls is not None
    assert cls.__qualname__ == "_PairsDisclosure"
    assert issubclass(cls, cointegration_routes.CointScannerResponse)


# ---------------------------------------------------------------------------
# 5. filings_alerts.py & derivatives.py: asyncio.to_thread offloading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filings_alerts_crud_offloaded_to_thread(tmp_path: Path):
    svc = FilingsAlertsService(db_path=tmp_path / "alerts_offload.sqlite")
    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    with patch.object(filings_alerts_api.asyncio, "to_thread", side_effect=spy_to_thread):
        created = await filings_alerts_api.create_alert_rule(
            payload=filings_alerts_api.AlertRuleCreateRequest(
                ticker="INFY.NS", rule_type="price_above", threshold=1900.0
            ),
            service=svc,
        )
        listed = await filings_alerts_api.list_alert_rules(
            ticker="INFY.NS", enabled_only=False, service=svc
        )
        toggled = await filings_alerts_api.toggle_alert_rule(
            rule_id=created["id"],
            payload=filings_alerts_api.AlertRuleToggleRequest(enabled=False),
            service=svc,
        )
        deleted = await filings_alerts_api.delete_alert_rule(
            rule_id=created["id"], service=svc
        )

    assert listed["count"] == 1
    assert toggled["enabled"] is False
    assert deleted["deleted"] is True
    assert to_thread_calls == ["create_rule", "list_rules", "toggle_rule", "delete_rule"]


@pytest.mark.asyncio
async def test_derivatives_greeks_and_payoff_offloaded_to_thread():
    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    with patch.object(derivatives_api.asyncio, "to_thread", side_effect=spy_to_thread):
        single = await derivatives_api.calculate_greeks(
            derivatives_api.GreeksRequestItem(
                spot=24000.0, strike=24000.0, time_to_expiry=0.1, volatility=0.15
            )
        )
        batch = await derivatives_api.calculate_greeks(
            derivatives_api.GreeksBatchRequest(
                items=[
                    derivatives_api.GreeksRequestItem(
                        spot=24000.0, strike=24000.0, time_to_expiry=0.1, volatility=0.15
                    )
                ]
            )
        )
        payoff = await derivatives_api.calculate_strategy_payoff(
            derivatives_api.PayoffRequest(
                spot=24000.0,
                legs=[
                    derivatives_api.PayoffLegRequest(
                        option_type="call", side="long", strike=24000.0, premium=120.0
                    )
                ],
                points=11,
            )
        )

    assert math.isfinite(single["price"])
    assert batch["count"] == 1
    assert "points" in payoff or "payoffs" in payoff or len(payoff) > 0
    assert to_thread_calls == [
        "calculate_greeks",
        "_calculate_greeks_batch",
        "calculate_strategy_payoff",
    ]


# ---------------------------------------------------------------------------
# 6. websocket.py: malformed JSON returns error without disconnecting
# ---------------------------------------------------------------------------


def test_websocket_malformed_json_returns_error_and_stays_connected():
    mini_app = FastAPI()
    mini_app.include_router(ws_api.router, prefix="/api/v1/ws")

    async def noop_bg():
        await asyncio.sleep(60)

    with (
        patch.object(ws_api, "_trusted_websocket", return_value=True),
        patch.object(ws_api, "background_updates", new=noop_bg),
    ):
        client = TestClient(mini_app)
        with client.websocket_connect("/api/v1/ws/ws/test-client-json") as ws:
            ws.send_text("{this is not valid json")
            err = ws.receive_json()
            assert err["type"] == "error"
            assert "Malformed JSON" in err["detail"]

            ws.send_text(json.dumps({"type": "ping"}))
            pong = ws.receive_json()
            assert pong["type"] == "pong"


# ---------------------------------------------------------------------------
# 7. database.py & migrations.py: memory URI check + atomic DDL rollback
# ---------------------------------------------------------------------------


def test_memory_uri_detection_in_database_and_migrations():
    mem_uri = "sqlite+aiosqlite:///file:shared_mem?mode=memory&cache=shared&uri=true"
    assert resolve_sqlite_path_from_url(mem_uri) is None

    url = db_mod.make_url(mem_uri)
    database = url.database or ""
    is_memory = (
        database == ":memory:"
        or "mode=memory" in database
        or url.query.get("mode") == "memory"
        or "mode=memory" in (url.query.get("uri", "") or "")
    )
    assert is_memory is True


def test_sqlite_migrations_rollback_ddl_atomically_on_failure(tmp_path: Path):
    db_path = tmp_path / "atomic_ddl.sqlite"
    failing_migrations = (
        SQLiteMigration(
            version="0001",
            name="0001_good_table",
            statements=("CREATE TABLE good_table (id INTEGER PRIMARY KEY)",),
        ),
        SQLiteMigration(
            version="0002",
            name="0002_partial_ddl_failure",
            statements=(
                "CREATE TABLE must_be_rolled_back (id INTEGER PRIMARY KEY)",
                "CREATE TABLE INVALID SYNTAX HERE (((",
            ),
        ),
    )

    runner = SQLiteMigrationRunner(db_path, migrations=failing_migrations)
    with pytest.raises(sqlite3.OperationalError):
        runner.run_pending()

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        applied = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    finally:
        conn.close()

    assert "good_table" in tables
    assert "must_be_rolled_back" not in tables
    assert applied == ["0001"]


# ---------------------------------------------------------------------------
# 8. cache_service.py: preserve metrics_registry + short-TTL runtime config cache
# ---------------------------------------------------------------------------


def test_clear_service_memos_preserves_observability_metrics():
    metrics_registry.reset()
    metrics_registry.record_request("GET /api/v1/health", 200, 1.5)
    before = metrics_registry.snapshot()
    assert before["requests_total"] == 1

    cleared = clear_service_memos()
    assert "observability_metrics" not in cleared
    after = metrics_registry.snapshot()
    assert after["requests_total"] == 1
    assert "GET /api/v1/health" in after["routes"]


@pytest.mark.asyncio
async def test_cache_service_runtime_config_memoized_and_invalidated(test_db):
    invalidate_runtime_config_cache()
    test_db.add(AppSetting(key="cache_ttl_minutes", value="45"))
    test_db.add(AppSetting(key="enable_cache", value="true"))
    await test_db.commit()

    svc = CacheService(test_db, ttl_minutes=60)
    exec_count = 0
    real_execute = test_db.execute

    async def counting_execute(stmt, *args, **kwargs):
        nonlocal exec_count
        sql = str(stmt).lstrip().upper()
        if sql.startswith("SELECT") and "APP_SETTINGS" in sql:
            exec_count += 1
        return await real_execute(stmt, *args, **kwargs)

    with patch.object(test_db, "execute", side_effect=counting_execute):
        c1 = await svc.get_runtime_config()
        c2 = await svc.get_runtime_config()
        await svc.set_cached_analytics("INFY.NS", "beta", 1.1, datetime(2026, 1, 1))
        c3 = await svc.get_runtime_config()

        assert c1.ttl_minutes == 45 and c1.enabled is True
        assert c2 == c1 and c3 == c1
        assert exec_count == 1  # single app_settings query across multiple reads/writes

        # Cache generation / clear_service_memos invalidates memo
        advance_cache_generation("test_invalidate")
        c4 = await svc.get_runtime_config()
        assert c4 == c1
        assert exec_count == 2

        # External DB commit updating AppSetting invalidates memo immediately
        await test_db.execute(
            AppSetting.__table__.update()
            .where(AppSetting.key == "cache_ttl_minutes")
            .values(value="15")
        )
        await test_db.commit()
        c5 = await svc.get_runtime_config()
        assert c5.ttl_minutes == 15
        assert exec_count == 3


# ---------------------------------------------------------------------------
# 9. sqlite_backup_service.py & lake_scheduler.py
# ---------------------------------------------------------------------------


def test_sqlite_backup_service_thread_safe_concurrent_backups(tmp_path: Path):
    db_path = tmp_path / "concurrent.sqlite"
    backup_dir = tmp_path / "backups"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT INTO t (val) VALUES ('ok')")
        conn.commit()
    finally:
        conn.close()

    svc = SQLiteBackupService(db_path=db_path, backup_dir=backup_dir, max_backups=3)
    assert hasattr(svc, "_lock")

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(svc.create_backup, label=f"t{i}") for i in range(6)]
        created = [f.result() for f in futs]

    assert len(created) == 6
    remaining = svc.list_backups()
    assert len(remaining) <= 3
    assert all(svc.verify_backup(p) for p in remaining)


@pytest.mark.asyncio
async def test_lake_scheduler_shields_coalesced_refresh_and_survives_loop_errors():
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_refresh(_datasets):
        started.set()
        await release.wait()
        return {"lake_ready": True, "datasets_refreshed": ["prices"], "status": "ok"}

    sched = LakeRefreshScheduler(interval_minutes=1, refresh_fn=slow_refresh, enabled=True)
    primary = asyncio.create_task(sched.trigger_refresh())
    await started.wait()

    waiter = asyncio.create_task(sched.trigger_refresh())
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    # Primary refresh must still be alive and complete cleanly
    release.set()
    res = await primary
    assert res["lake_ready"] is True
    assert res["coalesced"] is False

    # _run_loop survives unexpected errors in trigger_refresh
    calls = 0

    async def flaky_trigger():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient boom")
        return {"status": "ok"}

    loop_sched = LakeRefreshScheduler(interval_minutes=1, enabled=True)
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float) -> None:
        await real_sleep(0)

    with (
        patch.object(loop_sched, "trigger_refresh", side_effect=flaky_trigger),
        patch("app.services.lake_scheduler.asyncio.sleep", side_effect=fast_sleep),
    ):
        task = asyncio.create_task(loop_sched._run_loop())
        for _ in range(50):
            await real_sleep(0)
            if calls >= 2:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert calls >= 2


# ---------------------------------------------------------------------------
# 10. broker_ws_adapter.py & logger.py: secret redaction & WS bounds
# ---------------------------------------------------------------------------


def test_logger_redacts_tokens_and_preserves_caplog_propagation(caplog):
    raw = "wss://ws.kite.trade?access_token=SUPER_SECRET_123&api_key=MY_KEY_999 Bearer TOP_SECRET"
    redacted = redact_secrets(raw)
    assert "SUPER_SECRET_123" not in redacted
    assert "MY_KEY_999" not in redacted
    assert "TOP_SECRET" not in redacted
    assert "access_token=<REDACTED>" in redacted
    assert "api_key=<REDACTED>" in redacted
    assert "Bearer <REDACTED>" in redacted

    test_logger = setup_logger("app.test.w1_secret_redaction", level="INFO")
    assert any(isinstance(f, SecretRedactingFilter) for f in test_logger.filters)
    assert test_logger.propagate is True

    with caplog.at_level(logging.WARNING, logger="app.test.w1_secret_redaction"):
        test_logger.warning(
            "Connection failed: %s",
            RuntimeError("rejected wss://ws.kite.trade?access_token=LEAKED_TOKEN_XYZ"),
        )
    assert "LEAKED_TOKEN_XYZ" not in caplog.text
    assert "access_token=<REDACTED>" in caplog.text


@pytest.mark.asyncio
async def test_broker_ws_adapter_passes_bounds_and_redacts_error_logs(caplog):
    captured_kwargs: dict = {}

    @asynccontextmanager
    async def fake_connect(url, **kwargs):
        captured_kwargs.update(kwargs)
        raise RuntimeError(
            f"handshake failed for {url}&api_key=RAW_API_KEY_777"
        )
        yield  # pragma: no cover

    fake_ws_mod = types.ModuleType("websockets")
    fake_ws_mod.connect = fake_connect  # type: ignore[attr-defined]

    adapter = KiteTickAdapter(token="KITE_SECRET_ABC", token_map={738561: "RELIANCE.NS"})
    with (
        patch.dict(sys.modules, {"websockets": fake_ws_mod}),
        caplog.at_level(logging.WARNING, logger="app.services.broker_ws_adapter"),
    ):
        ticks = [t async for t in adapter.stream_ticks(["RELIANCE.NS"])]

    assert ticks == []
    assert captured_kwargs["max_size"] == _WS_MAX_MESSAGE_BYTES
    assert captured_kwargs["ping_interval"] == _WS_PING_INTERVAL_SECONDS
    assert captured_kwargs["ping_timeout"] == _WS_PING_TIMEOUT_SECONDS
    assert "KITE_SECRET_ABC" not in caplog.text
    assert "RAW_API_KEY_777" not in caplog.text
    assert "access_token=<REDACTED>" in caplog.text
    assert "api_key=<REDACTED>" in caplog.text
