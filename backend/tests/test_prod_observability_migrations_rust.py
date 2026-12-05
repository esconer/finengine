"""Production hardening tests: versioned SQLite migrations, observability
middleware + /api/v1/system/metrics (JSON & Prometheus), cache telemetry, and
Rust kernel wiring + parity for the 7 production-wired kernels.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.api import analytics as analytics_api
from app.core.observability import metrics_registry
from app.db.migrations import (
    BASELINE_MIGRATIONS,
    SQLiteMigration,
    SQLiteMigrationRunner,
    run_startup_migrations,
)
from app.services import ledger_service, rust_accel
from app.services.analytics_engine import AnalyticsEngine
from app.services.cache_service import get_cache_generation
from app.services.derivatives_service import DerivativesService
from app.services.filings_alerts_service import FilingsAlertsService
from app.services.market_data_gateway import MarketDataGateway
from app.services.volatility_service import VolatilityService
from main import app


# ---------------------------------------------------------------------------
# 1. Versioned SQLite Migrations
# ---------------------------------------------------------------------------


def test_sqlite_migrations_idempotent_and_pre_migrate_backup(tmp_path: Path):
    db_path = tmp_path / "daisy_prod.sqlite"
    backup_dir = tmp_path / "backups"

    # Seed an existing DB with baseline tables so 0002 creates performance indexes
    # AND pre-migrate backup has an existing file to snapshot.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE portfolio_positions ("
            "id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, sector TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE stock_timeseries ("
            "id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, date TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO portfolio_positions (ticker, sector) VALUES ('RELIANCE.NS', 'Energy')"
        )
        conn.commit()
    finally:
        conn.close()

    runner = SQLiteMigrationRunner(db_path, backup_dir=backup_dir)
    first = runner.run_pending()
    assert first["applied"] == [m.version for m in BASELINE_MIGRATIONS]
    assert first["skipped"] == []
    assert first["backup_path"] is not None
    assert Path(first["backup_path"]).is_file()

    # Verify schema_migrations rows and created indexes
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert len(rows) == len(BASELINE_MIGRATIONS)
        assert [r[0] for r in rows] == ["0001", "0002"]
        assert rows[0][1] == "0001_schema_migrations_bootstrap"
        assert rows[1][1] == "0002_performance_indexes"
        assert all(r[2] and len(r[3]) == 64 for r in rows)

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "ix_portfolio_positions_sector" in indexes
        assert "ix_stock_timeseries_ticker_date_desc" in indexes
    finally:
        conn.close()

    # Re-running is strictly idempotent and does NOT create another backup
    second = runner.run_pending()
    assert second["applied"] == []
    assert second["skipped"] == ["0001", "0002"]
    assert second["backup_path"] is None


def test_sqlite_migrations_nonfatal_when_db_does_not_exist_yet(tmp_path: Path):
    db_path = tmp_path / "fresh" / "new_daisy.sqlite"
    backup_dir = tmp_path / "backups"
    assert not db_path.exists()

    custom = (
        *BASELINE_MIGRATIONS,
        SQLiteMigration(
            version="0003",
            name="0003_custom_note_table",
            statements=("CREATE TABLE IF NOT EXISTS _migration_smoke (id INTEGER PRIMARY KEY)",),
        ),
    )
    runner = SQLiteMigrationRunner(db_path, backup_dir=backup_dir, migrations=custom)
    result = runner.run_pending()
    assert result["applied"] == ["0001", "0002", "0003"]
    assert result["backup_path"] is None
    assert db_path.is_file()


def test_run_startup_migrations_skips_memory_urls():
    res = run_startup_migrations("sqlite+aiosqlite:///:memory:")
    assert res["status"] == "skipped_non_file"
    assert res["applied"] == []


# ---------------------------------------------------------------------------
# 2. Observability Middleware & /api/v1/system/metrics
# ---------------------------------------------------------------------------


def test_observability_middleware_request_id_json_logs_and_metrics(caplog):
    metrics_registry.reset()
    client = TestClient(app)

    with caplog.at_level(logging.INFO, logger="app.observability"):
        # Propagated X-Request-ID
        r1 = client.get("/health", headers={"X-Request-ID": "req-prod-123"})
        assert r1.status_code == 200
        assert r1.headers.get("X-Request-ID") == "req-prod-123"

        # Generated X-Request-ID when absent
        r2 = client.get("/api/v1/health")
        assert r2.status_code == 200
        gen_id = r2.headers.get("X-Request-ID")
        assert gen_id and len(gen_id) >= 16

    # Verify structured JSON log records
    parsed_logs = []
    for rec in caplog.records:
        if rec.name == "app.observability":
            parsed_logs.append(json.loads(rec.getMessage()))
    assert any(
        entry.get("request_id") == "req-prod-123"
        and entry.get("method") == "GET"
        and entry.get("path") == "/health"
        and entry.get("status") == 200
        and isinstance(entry.get("duration_ms"), (int, float))
        and "ts" in entry
        and "level" in entry
        for entry in parsed_logs
    )

    # JSON metrics endpoint
    m_json = client.get("/api/v1/system/metrics")
    assert m_json.status_code == 200
    payload = m_json.json()
    assert payload["requests_total"] >= 2
    assert "GET /health" in payload["routes"]
    route_stats = payload["routes"]["GET /health"]
    assert route_stats["count"] >= 1
    assert route_stats["errors"] == 0
    assert route_stats["p50_ms"] >= 0.0
    assert route_stats["p95_ms"] >= route_stats["p50_ms"]

    # Prometheus text exposition format
    m_prom = client.get("/api/v1/system/metrics?format=prometheus")
    assert m_prom.status_code == 200
    assert "text/plain" in m_prom.headers.get("content-type", "")
    body = m_prom.text
    assert "finengine_http_requests_total" in body
    assert 'route="GET /health"' in body
    assert "finengine_kernel_calls_total" in body
    assert "finengine_cache_events_total" in body


def test_ttl_cache_telemetry_instrumentation(tmp_path: Path):
    metrics_registry.reset()
    gen = get_cache_generation()

    # 1. MarketDataGateway
    MarketDataGateway.clear_cache()
    assert MarketDataGateway._cache_get(("unit", "k1"), gen) is None
    MarketDataGateway._cache_set(("unit", "k1"), gen, {"ok": True}, ttl_seconds=60.0)
    assert MarketDataGateway._cache_get(("unit", "k1"), gen) == {"ok": True}

    # 2. FilingsAlertsService
    svc = FilingsAlertsService(db_path=tmp_path / "alerts.sqlite")
    assert svc._feed_cache_get(("feed", "k1")) is None
    svc._feed_cache_set(("feed", "k1"), [{"title": "Filing"}])
    assert svc._feed_cache_get(("feed", "k1")) == [{"title": "Filing"}]

    # 3. DerivativesService
    DerivativesService.clear_cache()
    assert DerivativesService._chain_cache_get(("chain", "NIFTY"), gen) is None
    DerivativesService._chain_cache_set(
        ("chain", "NIFTY"), gen, {"spot": 24000.0}, ttl_seconds=60.0
    )
    assert DerivativesService._chain_cache_get(("chain", "NIFTY"), gen) == {"spot": 24000.0}

    snap = metrics_registry.snapshot()
    for cache_name in ("market_data_gateway", "filings_alerts", "derivatives_chain"):
        assert snap["caches"][cache_name]["hits"] >= 1
        assert snap["caches"][cache_name]["misses"] >= 1
        assert snap["caches"][cache_name]["hit_rate"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# 3. Rust Kernel Wiring, Telemetry & Rust-vs-Python Parity (All 7 Kernels)
# ---------------------------------------------------------------------------


def test_seven_wired_rust_kernels_parity_and_telemetry():
    metrics_registry.reset()
    rng = np.random.default_rng(2026)
    dates = pd.bdate_range("2024-01-02", periods=120)
    rets = pd.Series(rng.normal(0.0006, 0.013, size=120), index=dates)
    factor = pd.Series(rng.normal(0.0004, 0.011, size=120), index=dates)
    engine = AnalyticsEngine()

    # 1. compute_drawdown_series (parity + production _tear_sheet_payload)
    dd_r = rust_accel.compute_drawdown_series(rets.tolist())
    dd_p = rust_accel.compute_drawdown_series(rets.tolist(), force_python=True)
    assert np.allclose(dd_r[0], dd_p[0], atol=1e-12)
    assert math.isclose(dd_r[1], dd_p[1], abs_tol=1e-12)

    # 2. compute_rolling_sharpe_vol (parity + AnalyticsEngine + VolatilityService)
    vol_r, sr_r = rust_accel.compute_rolling_sharpe_vol(rets.tolist(), 21, 0.0, 252.0)
    vol_p, sr_p = rust_accel.compute_rolling_sharpe_vol(
        rets.tolist(), 21, 0.0, 252.0, force_python=True
    )
    assert np.allclose(vol_r, vol_p, atol=1e-11, equal_nan=True)
    assert np.allclose(sr_r, sr_p, atol=1e-11, equal_nan=True)
    eng_roll = engine.compute_rolling_sharpe_vol(rets, window=21)
    assert len(eng_roll["dates"]) == len(rets)
    assert eng_roll["rolling_volatility"][-1] is not None
    vs_roll = VolatilityService.calculate_rolling_realized_volatility(rets, window=21, min_periods=21)
    assert len(vs_roll) == len(rets) - 20

    # 3. compute_tear_sheet_metrics (parity + _tear_sheet_holding_metrics)
    ts_r = rust_accel.compute_tear_sheet_metrics(rets.tolist(), None, 0.065, 252.0)
    ts_p = rust_accel.compute_tear_sheet_metrics(
        rets.tolist(), None, 0.065, 252.0, force_python=True
    )
    for key in ("cagr", "calmar", "max_drawdown", "annualized_vol"):
        assert math.isclose(ts_r[key], ts_p[key], abs_tol=1e-11)
    holding_metrics, _ = analytics_api._tear_sheet_holding_metrics(rets)
    assert math.isclose(holding_metrics["max_drawdown"], round(ts_r["max_drawdown"], 6), abs_tol=1e-6)

    # 4. cornish_fisher_var (parity + AnalyticsEngine.calculate_cornish_fisher_var)
    cf_r = rust_accel.cornish_fisher_var(rets.tolist(), 0.95)
    cf_p = rust_accel.cornish_fisher_var(rets.tolist(), 0.95, force_python=True)
    assert math.isclose(cf_r, cf_p, abs_tol=1e-11)
    cf_eng = engine.calculate_cornish_fisher_var(rets, confidence=0.95)
    assert cf_eng is not None and math.isclose(cf_eng, -cf_r, abs_tol=1e-11)

    # 5. stress_test_portfolio (parity)
    st_r = rust_accel.stress_test_portfolio([0.6, 0.4], -0.20, [1.2, 0.8], [1.0, 1.1])
    st_p = rust_accel.stress_test_portfolio(
        [0.6, 0.4], -0.20, [1.2, 0.8], [1.0, 1.1], force_python=True
    )
    assert math.isclose(st_r[0], st_p[0], abs_tol=1e-12)
    assert np.allclose(st_r[1], st_p[1], atol=1e-12)

    # 6. fifo_indian_tax_lots (parity + ledger_service.simulate_fifo_indian_tax_lots)
    trades = [
        (17000, 10.0, 100.0, True, 120.0),
        (17500, 5.0, 150.0, False, None),
        (17510, 5.0, 140.0, True, None),
        (17600, 5.0, 160.0, False, None),
    ]
    f_r = rust_accel.fifo_indian_tax_lots(trades)
    f_p = rust_accel.fifo_indian_tax_lots(trades, force_python=True)
    assert math.isclose(f_r[0], f_p[0], abs_tol=1e-12)
    assert math.isclose(f_r[1], f_p[1], abs_tol=1e-12)
    sim = ledger_service.simulate_fifo_indian_tax_lots(trades)
    assert math.isclose(sim["stcg"], f_r[0], abs_tol=1e-12)
    assert math.isclose(sim["ltcg"], f_r[1], abs_tol=1e-12)
    assert len(sim["matched_lots"]) == 2

    # 7. rolling_factor_regression (parity + AnalyticsEngine.compute_rolling_factor_regression)
    a_r, b_r, r2_r = rust_accel.rolling_factor_regression(rets.tolist(), factor.tolist(), 30)
    a_p, b_p, r2_p = rust_accel.rolling_factor_regression(
        rets.tolist(), factor.tolist(), 30, force_python=True
    )
    assert np.allclose(a_r, a_p, atol=1e-11, equal_nan=True)
    assert np.allclose(b_r, b_p, atol=1e-11, equal_nan=True)
    assert np.allclose(r2_r, r2_p, atol=1e-11, equal_nan=True)
    roll_fac = engine.compute_rolling_factor_regression(rets, factor, window=30)
    assert len(roll_fac["dates"]) == len(rets)
    assert roll_fac["beta"][-1] is not None

    # Verify telemetry recorded all 7 kernels
    snap = metrics_registry.snapshot()
    expected_engine = "rust" if rust_accel.is_rust_available() else "python"
    for kernel_name in (
        "compute_drawdown_series",
        "compute_rolling_sharpe_vol",
        "compute_tear_sheet_metrics",
        "cornish_fisher_var",
        "stress_test_portfolio",
        "fifo_indian_tax_lots",
        "rolling_factor_regression",
    ):
        assert kernel_name in snap["kernels"], f"Missing telemetry for {kernel_name}"
        assert snap["kernels"][kernel_name][expected_engine] >= 1
        assert snap["kernels"][kernel_name]["python"] >= 1
