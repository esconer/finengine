"""Wave 8 W8-FE-RUST-CORE differential parity, speedup, vectorization, and SQLite WAL tests."""

from __future__ import annotations

import inspect
import os
import time
from pathlib import Path

import finengine_core
import numpy as np
import pandas as pd
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.database import set_sqlite_pragma
from app.services import backtest_service, cointegration_service, rust_accel, screener_service


# ---------------------------------------------------------------------------
# 1. backtest_walkforward_pnl: Differential Parity, Guards, and Speedup
# ---------------------------------------------------------------------------


def test_backtest_walkforward_pnl_differential_parity():
    """Rust `backtest_walkforward_pnl` matches NumPy reference to < 1e-9."""
    rng = np.random.default_rng(20261205)
    t_days, n_assets = 504, 12
    returns = rng.normal(0.0004, 0.014, size=(t_days, n_assets))
    rebal_indices = list(range(60, t_days, 21))
    n_rebal = len(rebal_indices)

    raw_w = rng.dirichlet(np.ones(n_assets), size=n_rebal)
    init_w = np.full(n_assets, 1.0 / n_assets, dtype=np.float64)
    cost_bps = 11.125

    # Direct PyO3 call
    r_rets, r_eq, r_tos, r_drag = finengine_core.backtest_walkforward_pnl(
        returns.tolist(),
        raw_w.tolist(),
        rebal_indices,
        cost_bps,
        init_w.tolist(),
    )
    # Wrapper Rust fast path (bytes)
    w_rets, w_eq, w_tos, w_drag = rust_accel.backtest_walkforward_pnl(
        returns,
        raw_w,
        rebal_indices,
        cost_bps,
        initial_weights=init_w,
        force_python=False,
    )
    # Pure Python/NumPy reference
    p_rets, p_eq, p_tos, p_drag = rust_accel.backtest_walkforward_pnl(
        returns,
        raw_w,
        rebal_indices,
        cost_bps,
        initial_weights=init_w,
        force_python=True,
    )

    assert np.all(np.isfinite(r_rets)) and np.all(np.isfinite(r_eq))
    assert np.max(np.abs(np.asarray(r_rets) - p_rets)) < 1e-9
    assert np.max(np.abs(np.asarray(r_eq) - p_eq)) < 1e-9
    assert np.max(np.abs(np.asarray(r_tos) - p_tos)) < 1e-9
    assert abs(r_drag - p_drag) < 1e-9

    assert np.max(np.abs(w_rets - p_rets)) < 1e-9
    assert np.max(np.abs(w_eq - p_eq)) < 1e-9
    assert np.max(np.abs(w_tos - p_tos)) < 1e-9
    assert abs(w_drag - p_drag) < 1e-9


def test_backtest_walkforward_pnl_pit_nan_and_guards():
    """PIT NaN cells renormalize cleanly with zero NaN leakage; invalid inputs raise."""
    returns = np.array(
        [
            [0.01, -0.02, np.nan],
            [0.02, 0.01, 0.03],
            [0.015, np.nan, 0.02],
            [-0.01, np.nan, 0.04],
        ],
        dtype=np.float64,
    )
    weights = np.array([[0.5, 0.5, 0.0], [0.4, 0.0, 0.6]], dtype=np.float64)
    rebal_indices = [0, 2]

    r_rets, r_eq, r_tos, r_drag = rust_accel.backtest_walkforward_pnl(
        returns, weights, rebal_indices, 10.0, force_python=False
    )
    p_rets, p_eq, p_tos, p_drag = rust_accel.backtest_walkforward_pnl(
        returns, weights, rebal_indices, 10.0, force_python=True
    )

    assert np.all(np.isfinite(r_rets))
    assert np.all(np.isfinite(r_eq))
    assert np.max(np.abs(r_rets - p_rets)) < 1e-12
    assert np.max(np.abs(r_eq - p_eq)) < 1e-12
    assert np.max(np.abs(r_tos - p_tos)) < 1e-12
    assert abs(r_drag - p_drag) < 1e-12

    # Invalid inputs rejected
    with pytest.raises(ValueError):
        finengine_core.backtest_walkforward_pnl([[0.01]], [[1.0]], [0], -5.0)
    with pytest.raises(ValueError):
        finengine_core.backtest_walkforward_pnl([[0.01]], [[float("nan")]], [0], 0.0)
    with pytest.raises(ValueError):
        finengine_core.backtest_walkforward_pnl([[0.01], [0.02]], [[1.0], [1.0]], [1, 1], 0.0)
    with pytest.raises(ValueError):
        finengine_core.backtest_walkforward_pnl([[-1.0]], [[1.0]], [0], 0.0)


@pytest.mark.slow
def test_backtest_walkforward_pnl_speedup():
    """Rust PnL kernel parity and measurable speedup over Python on a realistic matrix."""
    rng = np.random.default_rng(7)
    t_days, n_assets = 2520, 50
    returns = rng.normal(0.0003, 0.015, size=(t_days, n_assets))
    rebal_indices = list(range(252, t_days, 21))
    weights = rng.dirichlet(np.ones(n_assets), size=len(rebal_indices))
    init_w = np.full(n_assets, 1.0 / n_assets, dtype=np.float64)

    # Warm-up
    rust_accel.backtest_walkforward_pnl(returns, weights, rebal_indices, 11.125, initial_weights=init_w)

    t0 = time.perf_counter()
    py_res = None
    for _ in range(5):
        py_res = rust_accel.backtest_walkforward_pnl(
            returns, weights, rebal_indices, 11.125, initial_weights=init_w, force_python=True
        )
    py_sec = time.perf_counter() - t0

    t1 = time.perf_counter()
    rs_res = None
    for _ in range(5):
        rs_res = rust_accel.backtest_walkforward_pnl(
            returns, weights, rebal_indices, 11.125, initial_weights=init_w, force_python=False
        )
    rs_sec = time.perf_counter() - t1

    assert py_res is not None and rs_res is not None
    assert np.max(np.abs(rs_res[0] - py_res[0])) < 1e-12
    assert np.max(np.abs(rs_res[1] - py_res[1])) < 1e-12
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert rs_sec < py_sec, f"Expected Rust ({rs_sec:.4f}s) < Python ({py_sec:.4f}s)"


# ---------------------------------------------------------------------------
# 2. batch_ou_adf_screen: Differential Parity, Collinear Refusal, and Speedup
# ---------------------------------------------------------------------------


def _synthetic_log_price_panel(n_rows: int = 240, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = np.cumsum(rng.normal(0.0005, 0.015, size=n_rows)) + 5.0

    # Stationary AR(1) spread (phi = 0.78 -> half-life ~ 2.79 days)
    spread = np.zeros(n_rows, dtype=np.float64)
    eps = rng.normal(0.0, 0.02, size=n_rows)
    for t in range(1, n_rows):
        spread[t] = 0.78 * spread[t - 1] + eps[t]

    col0 = 0.4 + 1.5 * base + spread  # cointegrated with col1
    col1 = base
    col2 = 2.0 + 3.0 * col1  # exact collinear with col1 -> MUST be skipped for (1, 2)
    col3 = np.full(n_rows, 4.5, dtype=np.float64)  # constant -> MUST be skipped
    col4 = np.cumsum(rng.normal(0.0, 0.02, size=n_rows)) + 4.0  # independent random walk
    col5 = col0.copy()
    col5[5] = np.nan  # NaN row handled pairwise-cleanly
    return np.column_stack([col0, col1, col2, col3, col4, col5])


@pytest.mark.parametrize("adf_lags", [0, 1])
def test_batch_ou_adf_screen_differential_parity_and_collinear_skip(adf_lags: int):
    """Rust `batch_ou_adf_screen` matches NumPy reference to < 1e-9 and skips collinear/constant legs."""
    log_prices = _synthetic_log_price_panel(n_rows=240, seed=101 + adf_lags)

    direct = finengine_core.batch_ou_adf_screen(log_prices.tolist(), 30.0, -2.5, adf_lags)
    wrapped = rust_accel.batch_ou_adf_screen(
        log_prices, max_half_life=30.0, adf_t_threshold=-2.5, adf_lags=adf_lags, force_python=False
    )
    py_ref = rust_accel.batch_ou_adf_screen(
        log_prices, max_half_life=30.0, adf_t_threshold=-2.5, adf_lags=adf_lags, force_python=True
    )

    assert len(direct) == len(py_ref) == len(wrapped)
    assert len(direct) >= 1

    pair_keys = {(i, j) for (i, j, _, _, _) in direct}
    assert (0, 1) in pair_keys
    assert (1, 2) not in pair_keys  # collinear zero-variance spread skipped
    assert (0, 5) not in pair_keys  # identical (minus 1 NaN) zero-variance spread skipped
    assert all(3 not in (i, j) for (i, j) in pair_keys)  # constant leg skipped

    for r_row, w_row, p_row in zip(direct, wrapped, py_ref):
        assert r_row[:2] == p_row[:2] == w_row[:2]
        for k in (2, 3, 4):
            assert np.isfinite(r_row[k])
            assert abs(r_row[k] - p_row[k]) < 1e-9
            assert abs(w_row[k] - p_row[k]) < 1e-9


@pytest.mark.slow
def test_batch_ou_adf_screen_speedup():
    """Rayon-parallel `batch_ou_adf_screen` delivers measurable speedup on realistic universe."""
    rng = np.random.default_rng(123)
    t_days, n_assets = 400, 40  # 780 pairs
    log_prices = np.cumsum(rng.normal(0.0002, 0.015, size=(t_days, n_assets)), axis=0) + 5.0
    # Inject a few cointegrated pairs
    for k in range(5):
        s = np.zeros(t_days)
        e = rng.normal(0.0, 0.02, size=t_days)
        for t in range(1, t_days):
            s[t] = 0.75 * s[t - 1] + e[t]
        log_prices[:, k + 5] = 1.2 * log_prices[:, k] + s

    # Warm-up
    rust_accel.batch_ou_adf_screen(log_prices, max_half_life=40.0, adf_t_threshold=-2.5)

    t0 = time.perf_counter()
    py_res = rust_accel.batch_ou_adf_screen(
        log_prices, max_half_life=40.0, adf_t_threshold=-2.5, force_python=True
    )
    py_sec = time.perf_counter() - t0

    t1 = time.perf_counter()
    rs_res = rust_accel.batch_ou_adf_screen(
        log_prices, max_half_life=40.0, adf_t_threshold=-2.5, force_python=False
    )
    rs_sec = time.perf_counter() - t1

    assert len(rs_res) == len(py_res)
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert rs_sec < py_sec, f"Expected Rust ({rs_sec:.4f}s) < Python ({py_sec:.4f}s)"


# ---------------------------------------------------------------------------
# 3. Service Wiring: Backtest PIT Vectorization, Cointegration, Screener
# ---------------------------------------------------------------------------


def test_backtest_pit_snapshot_vectorized_parity_and_walkforward():
    """Vectorized PIT snapshot mask matches reference cell logic and feeds Rust walk-forward."""
    dates = pd.bdate_range("2024-01-01", periods=80)
    rng = np.random.default_rng(99)
    df = pd.DataFrame(
        rng.normal(0.0005, 0.01, size=(len(dates), 4)),
        index=dates,
        columns=["A", "B", "C", "NEVER"],
    )
    snapshots = {
        dates[10]: ["A", "B"],
        dates[40]: ["B", "C"],
        dates[60]: ["A", "C"],
    }

    masked, active_bool, meta = backtest_service._filter_pit_universe_with_mask(df, snapshots)
    assert meta["pit_filtered"] is True
    # Before dates[10]: all 4 cols pre-entry (10 * 4 = 40)
    # NEVER: always pre-entry (80 total; 70 after dates[10])
    # C: pre-entry for dates[10..39] (30 bars)
    # A: post-exit for dates[40..59] (20 bars)
    # B: post-exit for dates[60..79] (20 bars)
    assert meta["excluded_pre_entry_bars"] == 40 + 70 + 30
    assert meta["excluded_post_exit_bars"] == 20 + 20
    assert active_bool[0].sum() == 0
    assert active_bool[10].tolist() == [True, True, False, False]
    assert active_bool[40].tolist() == [False, True, True, False]
    assert active_bool[60].tolist() == [True, False, True, False]
    assert masked.iloc[0].isna().all()

    res = backtest_service.run_walk_forward_backtest(
        df[["A", "B", "C"]],
        strategy="equal_weight",
        rebalance_freq_days=10,
        lookback_days=20,
        transaction_cost_bps=11.125,
    )
    assert res["simulated_days"] == 60
    assert res["total_rebalances"] == 6
    assert len(res["equity_curve"]) == 60


def test_cointegration_service_batch_prescreen_wiring():
    """`batch_screen_cointegration_pairs` wires Rust screen cleanly and skips collinear pairs."""
    dates = pd.bdate_range("2024-01-01", periods=200)
    panel = _synthetic_log_price_panel(n_rows=200, seed=55)
    prices = np.exp(panel)
    price_data = {
        "AAA.NS": pd.Series(prices[:, 0], index=dates),
        "BBB.NS": pd.Series(prices[:, 1], index=dates),
        "CCC.NS": pd.Series(prices[:, 2], index=dates),  # collinear with BBB
        "DDD.NS": pd.Series(prices[:, 3], index=dates),  # constant
    }

    hits = cointegration_service.batch_screen_cointegration_pairs(
        price_data, max_half_life=30.0, adf_t_threshold=-2.5
    )
    pairs = {(h["ticker_a"], h["ticker_b"]) for h in hits}
    assert ("AAA.NS", "BBB.NS") in pairs
    assert ("BBB.NS", "CCC.NS") not in pairs
    assert all("DDD.NS" not in p for p in pairs)


def test_screener_service_vectorized_and_duckdb_parquet(tmp_path: Path):
    """`screener_service` has zero `iterrows()` calls and supports DuckDB Parquet filtering."""
    src = inspect.getsource(screener_service)
    assert "iterrows(" not in src

    df = pd.DataFrame(
        [
            {
                "Symbol": "TCS",
                "Name": "Tata Consultancy Services",
                "Price": 3900.0,
                "MarketCap_Cr": 1400000.0,
                "PE": 28.0,
                "ROCE_%": 55.0,
                "ROE_%": 45.0,
                "DivYield_%": 1.5,
                "BookValue": 250.0,
            },
            {
                "Symbol": "500112",
                "Name": "State Bank of India",
                "Price": 800.0,
                "MarketCap_Cr": 700000.0,
                "PE": 11.0,
                "ROCE_%": 16.0,
                "ROE_%": 18.0,
                "DivYield_%": 1.8,
                "BookValue": None,
            },
        ]
    )

    records = screener_service._dataframe_to_screen_records(df, include_book_value=True)
    assert len(records) == 2
    assert records[0]["ticker"] == "TCS.NS"
    assert records[1]["ticker"] == "500112.BO"
    assert records[1]["book_value"] is None

    parquet_file = tmp_path / "market_screener_latest.parquet"
    df.to_parquet(parquet_file, index=False)

    filtered = screener_service.query_screener_parquet(
        parquet_file, min_roce=20.0, max_pe=30.0, min_mcap_cr=500000.0
    )
    assert len(filtered) == 1
    assert filtered[0]["symbol"] == "TCS"
    assert filtered[0]["ticker"] == "TCS.NS"


# ---------------------------------------------------------------------------
# 4. SQLite WAL Page-Cache Tuning Pragmas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sqlite_wal_cache_size_and_autocheckpoint_pragmas(tmp_path: Path):
    """`set_sqlite_pragma` configures cache_size=-64000 and wal_autocheckpoint=1000."""
    db_file = tmp_path / "wal_tuned.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        echo=False,
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):
        set_sqlite_pragma(dbapi_connection, connection_record)

    try:
        async with engine.connect() as conn:
            cache_size = (await conn.execute(text("PRAGMA cache_size"))).scalar()
            autocheckpoint = (await conn.execute(text("PRAGMA wal_autocheckpoint"))).scalar()
            journal_mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()

        assert str(journal_mode).lower() == "wal"
        assert int(cache_size) == -64000
        assert int(autocheckpoint) == 1000
    finally:
        await engine.dispose()
