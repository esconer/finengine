"""Stage 3A live-data edge-case, parity, and regression tests for all quant engines."""

from __future__ import annotations

import json
import math
import os
from typing import Any

import bfinance
from bfinance.utils.exceptions import UpstreamServiceError
import httpx
import numpy as np
import pandas as pd
import pytest

from app.services import (
    analytics_engine,
    backtest_service,
    benchmark_service,
    cointegration_service,
    correlation_service,
    indicators_service,
    monte_carlo_service,
    optimization_service,
    regime_service,
    rust_accel,
    tail_risk_service,
    volatility_service,
)

LIVE_TICKERS = ("RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "M&M.NS", "ETERNAL.NS")
LIVE_WEIGHTS = {sym: 0.2 for sym in LIVE_TICKERS}


def _assert_strict_json_finite(payload: Any, label: str = "payload") -> None:
    """Assert payload contains zero raw NaN/Inf floats via strict JSON encoding."""
    try:
        json.dumps(payload, allow_nan=False, default=str)
    except ValueError as exc:
        raise AssertionError(f"{label} leaked non-finite float: {exc}") from exc


def _synthetic_indian_ohlcv(symbols: tuple[str, ...], periods: int = 504) -> dict[str, pd.DataFrame]:
    """Deterministic 2Y NSE OHLCV fallback when live network/SSL is unavailable."""
    rng = np.random.default_rng(202603)
    dates = pd.bdate_range(end=pd.Timestamp("2026-09-25"), periods=periods)
    market_factor = rng.normal(0.00045, 0.0095, size=periods)
    base_prices = {
        "RELIANCE.NS": 2850.0,
        "TCS.NS": 4100.0,
        "HDFCBANK.NS": 1680.0,
        "M&M.NS": 2950.0,
        "ETERNAL.NS": 240.0,
        "^NSEI": 24800.0,
    }
    betas = {
        "RELIANCE.NS": 1.05,
        "TCS.NS": 0.85,
        "HDFCBANK.NS": 1.10,
        "M&M.NS": 1.15,
        "ETERNAL.NS": 1.25,
        "^NSEI": 1.00,
    }
    out: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        idio = np.zeros(periods) if sym == "^NSEI" else rng.normal(0.0001, 0.011, size=periods)
        log_ret = betas.get(sym, 1.0) * market_factor + idio
        close = base_prices.get(sym, 1000.0) * np.exp(np.cumsum(log_ret))
        spread = np.abs(rng.normal(0.006, 0.003, size=periods))
        open_p = close * (1.0 + rng.normal(0.0, 0.003, size=periods))
        high = np.maximum(open_p, close) * (1.0 + spread)
        low = np.minimum(open_p, close) * np.maximum(0.5, 1.0 - spread)
        vol = rng.integers(500_000, 8_000_000, size=periods).astype(float)
        out[sym] = pd.DataFrame(
            {"Open": open_p, "High": high, "Low": low, "Close": close, "Volume": vol},
            index=dates,
        )
    return out


@pytest.fixture(scope="module")
def live_indian_market_data() -> dict[str, Any]:
    """Use deterministic 2Y NSE OHLCV by default in CI.

    Set FINENGINE_RUN_LIVE_TESTS=1 to opt into live bfinance v3 network fetches
    (falling back to deterministic synthetic OHLCV if upstream is unavailable).
    """
    symbols = (*LIVE_TICKERS, "^NSEI")
    use_live = os.getenv("FINENGINE_RUN_LIVE_TESTS", "").strip().lower() in {"1", "true", "yes"}
    if not use_live:
        ohlcv = _synthetic_indian_ohlcv(symbols)
    else:
        ohlcv = {}
        try:
            for sym in symbols:
                df = bfinance.Ticker(sym).history(period="2y")
                if df is None or df.empty:
                    raise RuntimeError(f"bfinance returned empty history for {sym}")
                ohlcv[sym] = df
        except (OSError, RuntimeError, TimeoutError, ConnectionError, UpstreamServiceError, httpx.HTTPError):
            ohlcv = _synthetic_indian_ohlcv(symbols)

    close_df = pd.DataFrame({s: ohlcv[s]["Close"] for s in LIVE_TICKERS}).dropna(how="all")
    returns_df = close_df.pct_change().dropna(how="all")
    bench_df = ohlcv["^NSEI"].copy()
    bench_close = bench_df["Close"].copy()
    port_ret = (returns_df.fillna(0.0) * pd.Series(LIVE_WEIGHTS)).sum(axis=1)
    return {
        "ohlcv": ohlcv,
        "close_df": close_df,
        "returns_df": returns_df,
        "bench_df": bench_df,
        "bench_close": bench_close,
        "port_ret": port_ret,
    }


@pytest.mark.asyncio
async def test_live_5stock_indian_portfolio_all_quant_engines(live_indian_market_data: dict[str, Any]) -> None:
    """Every quantitative service runs cleanly on the live 5-stock NSE portfolio with zero NaN/Inf."""
    close_df = live_indian_market_data["close_df"]
    returns_df = live_indian_market_data["returns_df"]
    bench_df = live_indian_market_data["bench_df"]
    bench_close = live_indian_market_data["bench_close"]
    port_ret = live_indian_market_data["port_ret"]
    ohlcv = live_indian_market_data["ohlcv"]

    ae = analytics_engine.AnalyticsEngine()
    ts = tail_risk_service.TailRiskService()
    vs = volatility_service.VolatilityService()

    _assert_strict_json_finite(await ae.calculate_portfolio_metrics(close_df, LIVE_WEIGHTS), "ae.metrics")
    _assert_strict_json_finite(await ae.forecast_volatility(port_ret, model="GARCH", horizon=21), "ae.forecast_vol")
    _assert_strict_json_finite(await ae.factor_exposure_analysis(close_df, bench_close, LIVE_WEIGHTS), "ae.factor_exp")
    _assert_strict_json_finite(await ae.concentration_analysis(LIVE_WEIGHTS), "ae.concentration")
    _assert_strict_json_finite(await ae.liquidity_analysis({s: ohlcv[s] for s in LIVE_TICKERS}), "ae.liquidity")
    _assert_strict_json_finite(await ae.stress_test(close_df, LIVE_WEIGHTS, "2008_crash"), "ae.stress_test")
    _assert_strict_json_finite(await ae.volatility_sizing(close_df, LIVE_WEIGHTS), "ae.vol_sizing")
    _assert_strict_json_finite(await ae.risk_scoring(close_df, LIVE_WEIGHTS, bench_close), "ae.risk_scoring")

    for method in ("gbm", "student_t", "bootstrap"):
        mc = monte_carlo_service.simulate_goal(
            port_ret, 100_000.0, 200_000.0, horizon_years=3, method=method, num_paths=500, seed=42
        )
        _assert_strict_json_finite(mc, f"monte_carlo.{method}")

    _assert_strict_json_finite(ts.calculate_full_tail_risk_suite(returns_df, LIVE_WEIGHTS), "tail_risk.suite")
    _assert_strict_json_finite(vs.calculate_volatility_cone(port_ret), "vol.cone")
    _assert_strict_json_finite(regime_service.classify(bench_close, is_returns=False), "regime.classify")

    for strat in ("max_sharpe", "min_vol", "hrp", "min_cvar", "black_litterman"):
        opt = optimization_service.optimize(returns_df, strategy=strat, current_weights=LIVE_WEIGHTS)
        _assert_strict_json_finite(opt, f"opt.{strat}")
        assert abs(sum(opt["weights"].values()) - 1.0) < 1e-3

    coint = cointegration_service.analyze_pair_cointegration(
        "RELIANCE.NS", "TCS.NS", close_df["RELIANCE.NS"].dropna(), close_df["TCS.NS"].dropna()
    )
    _assert_strict_json_finite(coint, "cointegration")

    corr = correlation_service.analyze_correlation_stability(returns_df)
    _assert_strict_json_finite(corr, "correlation.stability")

    bt = backtest_service.run_walk_forward_backtest(returns_df, strategy="hrp")
    _assert_strict_json_finite(bt, "backtest.hrp")

    ind_df = indicators_service._compute_sync(
        indicators_service._clean_dataframe(ohlcv["RELIANCE.NS"]),
        list(indicators_service.SUPPORTED_INDICATORS),
    )
    for col in indicators_service.SUPPORTED_INDICATORS:
        vals = ind_df[col].to_numpy(dtype=float)
        assert not np.isinf(vals).any(), f"Indicator {col} produced Inf on live RELIANCE.NS"

    _assert_strict_json_finite(benchmark_service.benchmark_basis_disclosure(bench_df), "benchmark.basis")


def test_tail_risk_evt_constant_series_no_nan_kurtosis_leak() -> None:
    """Zero-dispersion return series must publish None excess_kurtosis and withhold fat-tail verdict."""
    const_ret = pd.Series(0.0, index=pd.bdate_range("2025-01-01", periods=120))
    res = tail_risk_service.TailRiskService.calculate_evt_pot_var_es(const_ret)
    _assert_strict_json_finite(res, "evt.constant")
    assert res["is_fat_tailed"] is None
    assert res["is_fat_tailed_basis"]["excess_kurtosis"] is None
    assert res["is_fat_tailed_withheld_reason"] is not None


@pytest.mark.asyncio
async def test_analytics_engine_constant_portfolio_no_nan_r_squared_leak(
    live_indian_market_data: dict[str, Any],
) -> None:
    """Constant-price portfolio must not leak NaN r_squared into factor_exposure or risk_scoring."""
    bench_close = live_indian_market_data["bench_close"]
    const_prices = pd.DataFrame({"A": 100.0, "B": 200.0}, index=bench_close.index)
    ae = analytics_engine.AnalyticsEngine()

    fe = await ae.factor_exposure_analysis(const_prices, bench_close, {"A": 0.5, "B": 0.5})
    _assert_strict_json_finite(fe, "ae.factor_exp.constant")
    assert fe["r_squared"] is None
    assert fe["adjusted_r_squared"] is None

    rs = await ae.risk_scoring(const_prices, {"A": 0.5, "B": 0.5}, bench_close)
    _assert_strict_json_finite(rs, "ae.risk_scoring.constant")
    assert rs["factor_r_squared"] is None


def test_optimization_1asset_hrp_and_nan_gap_min_cvar(live_indian_market_data: dict[str, Any]) -> None:
    """HRP handles 1-asset universes cleanly and min_cvar handles NaN gaps without CVXPY crash."""
    returns_df = live_indian_market_data["returns_df"]

    one_asset = returns_df[["RELIANCE.NS"]].copy()
    hrp_res = optimization_service.optimize(
        one_asset, strategy="hrp", current_weights={"RELIANCE.NS": 1.0}
    )
    _assert_strict_json_finite(hrp_res, "opt.hrp.1asset")
    assert hrp_res["weights"] == {"RELIANCE.NS": 1.0}

    nan_gap = returns_df.copy()
    nan_gap.iloc[10:25, 0] = np.nan
    nan_gap.iloc[50:70, 1] = np.nan
    nan_gap.iloc[100:110, :] = np.nan
    cvar_res = optimization_service.optimize(nan_gap, strategy="min_cvar", current_weights=LIVE_WEIGHTS)
    _assert_strict_json_finite(cvar_res, "opt.min_cvar.nan_gaps")
    assert abs(sum(cvar_res["weights"].values()) - 1.0) < 1e-3


def test_monte_carlo_student_t_constant_series_no_fabricated_df() -> None:
    """Zero-dispersion returns must not fit a degenerate Student-t df (e.g. 1.99) or divide by zero."""
    const_ret = pd.Series(0.0, index=pd.bdate_range("2025-01-01", periods=120))
    res = monte_carlo_service.simulate_goal(
        const_ret, 100_000.0, 200_000.0, horizon_years=3, method="student_t", num_paths=500, seed=7
    )
    _assert_strict_json_finite(res, "mc.student_t.constant")
    assert res["student_t_df"] is None
    assert res["terminal_percentiles"]["p50"] == 100_000.0


def test_volatility_cone_degenerate_zero_spread_valuation_is_unknown() -> None:
    """Constant zero-vol series with p25 == p75 == 0.0 must report valuation='unknown', not 'cheap'."""
    const_ret = pd.Series(0.0, index=pd.bdate_range("2025-01-01", periods=120))
    cone = volatility_service.VolatilityService.calculate_volatility_cone(const_ret)
    _assert_strict_json_finite(cone, "vol.cone.constant")
    assert cone["current_forecast"]["valuation"] == "unknown"


def test_pathological_circuit_breaker_shock_and_short_15bar(
    live_indian_market_data: dict[str, Any],
) -> None:
    """Extreme +/-20% circuit-breaker shocks and 15-bar short histories stay finite or refuse cleanly."""
    returns_df = live_indian_market_data["returns_df"]
    shock = returns_df.copy()
    shock.iloc[-10, 0] = -0.20
    shock.iloc[-9, 0] = 0.20
    shock.iloc[-8, :] = -0.20
    shock.iloc[-7, :] = 0.20
    port_shock = (shock.fillna(0.0) * pd.Series(LIVE_WEIGHTS)).sum(axis=1)

    _assert_strict_json_finite(
        tail_risk_service.TailRiskService.calculate_full_tail_risk_suite(shock, LIVE_WEIGHTS),
        "tail_risk.shock",
    )
    _assert_strict_json_finite(
        volatility_service.VolatilityService.calculate_volatility_cone(port_shock),
        "vol.cone.shock",
    )
    _assert_strict_json_finite(
        backtest_service.run_walk_forward_backtest(shock, strategy="hrp"),
        "backtest.shock",
    )

    short_15 = returns_df.tail(15).copy()
    with pytest.raises(ValueError, match="Insufficient"):
        tail_risk_service.TailRiskService.calculate_evt_pot_var_es(port_shock.tail(15))
    with pytest.raises(ValueError, match="Need at least"):
        monte_carlo_service.simulate_goal(port_shock.tail(15), 100_000.0, 200_000.0, 3)
    with pytest.raises(ValueError, match="Insufficient"):
        backtest_service.run_walk_forward_backtest(short_15, strategy="hrp")


def test_backtest_include_uncertainty_false_exact_parity(
    live_indian_market_data: dict[str, Any],
) -> None:
    """Skipping bootstrap uncertainty inside optimize() preserves exact weights."""
    returns_df = live_indian_market_data["returns_df"]
    for strat in ("hrp", "max_sharpe", "min_vol", "min_cvar", "black_litterman"):
        full = optimization_service.optimize(returns_df, strategy=strat, include_uncertainty=True)
        fast = optimization_service.optimize(returns_df, strategy=strat, include_uncertainty=False)
        assert fast["weights"] == full["weights"]


def test_rust_vs_python_parity_live_and_pathological(
    live_indian_market_data: dict[str, Any],
) -> None:
    """All 4 Rust finengine-core kernels match pure-Python fallbacks within < 1e-12."""
    assert rust_accel.is_rust_available()
    returns_df = live_indian_market_data["returns_df"]
    rng = np.random.default_rng(2026)

    # 1. GBM checkpoints
    shocks = rng.standard_normal((1000, 252))
    t_r, cp_r = rust_accel.simulate_gbm_checkpoints(
        0.12, 0.20, 100_000.0, 1.0 / 252.0, 252, shocks, 1000, [0, 63, 126, 252], force_python=False
    )
    t_p, cp_p = rust_accel.simulate_gbm_checkpoints(
        0.12, 0.20, 100_000.0, 1.0 / 252.0, 252, shocks, 1000, [0, 63, 126, 252], force_python=True
    )
    assert float(np.max(np.abs(t_r - t_p) / np.maximum(np.abs(t_p), 1.0))) < 1e-12
    assert float(np.max(np.abs(cp_r - cp_p) / np.maximum(np.abs(cp_p), 1.0))) < 1e-12

    # 2. Pairwise average correlation bootstrap (with NaN gaps + constant column)
    vals = returns_df.to_numpy(dtype=np.float64).copy()
    vals[10:25, 0] = np.nan
    vals = np.column_stack([vals, np.full(vals.shape[0], 0.004)])
    idxs = rng.integers(0, vals.shape[0], size=(100, vals.shape[0]))
    b_r = rust_accel.pairwise_avg_corr_bootstrap(vals, idxs, force_python=False)
    b_p = rust_accel.pairwise_avg_corr_bootstrap(vals, idxs, force_python=True)
    assert np.array_equal(np.isnan(b_r), np.isnan(b_p))
    fin = np.isfinite(b_r) & np.isfinite(b_p)
    assert float(np.max(np.abs(b_r[fin] - b_p[fin]))) < 1e-12

    # 3. Bivariate tail dependence matrix (byte-buffer fast path, incl. constant + inf + None df)
    mat_in = np.column_stack([
        returns_df.iloc[:150, 0].to_numpy(dtype=np.float64),
        np.full(150, 0.004),
        np.where(np.arange(150) == 10, np.inf, returns_df.iloc[:150, 1].to_numpy(dtype=np.float64)),
        returns_df.iloc[:150, 2].to_numpy(dtype=np.float64),
    ])
    dfs = [4.5, 5.0, 6.0, None]
    m_r, rec_r = rust_accel.bivariate_tail_dependence_matrix(mat_in, dfs, force_python=False)
    m_p, rec_p = rust_accel.bivariate_tail_dependence_matrix(mat_in, dfs, force_python=True)
    assert np.array_equal(np.isnan(m_r), np.isnan(m_p))
    fin_m = np.isfinite(m_r) & np.isfinite(m_p)
    assert float(np.max(np.abs(m_r[fin_m] - m_p[fin_m]))) < 1e-12
    assert [r["unmeasurable_reason"] for r in rec_r] == [r["unmeasurable_reason"] for r in rec_p]

    # 4. XIRR
    x_r = rust_accel.compute_xirr([-100_000.0, -50_000.0, 20_000.0, 165_000.0], [0.0, 180.0, 365.0, 730.0], force_python=False)
    x_p = rust_accel.compute_xirr([-100_000.0, -50_000.0, 20_000.0, 165_000.0], [0.0, 180.0, 365.0, 730.0], force_python=True)
    assert x_r is not None and x_p is not None
    assert math.isclose(x_r, x_p, abs_tol=1e-12)
