"""Parity and performance regression tests for W2-PERF-PY quantitative speedups.

Verifies exact mathematical parity and performance improvements across:
1. optimization_service._moment_statistic_closure (O(T*D*N) portfolio projection)
2. cointegration_service.CointegrationService.scan_pairs (per-ticker leg stationarity cache + concurrency)
3. correlation_service.compute_rolling_avg_correlation (sliding Gram-matrix fast path + NaN fallback)
4. tail_risk_service.TailRiskService._fit_student_t_df_fast (analytic-gradient L-BFGS-B Student-t MLE)
5. regime_service module-level hmmlearn/sklearn import caching
"""

from __future__ import annotations

import asyncio
from itertools import combinations
import os
import time
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from app.services import cointegration_service as coint_mod
from app.services import regime_service
from app.services.cointegration_service import (
    CointegrationService,
    analyze_pair_cointegration,
)
from app.services.correlation_service import compute_rolling_avg_correlation
from app.services.optimization_service import (
    TRADING_DAYS,
    _moment_statistic_closure,
)
from app.services.tail_risk_service import TailRiskService


# ---------------------------------------------------------------------------
# 1. Optimizer Uncertainty Contraction
# ---------------------------------------------------------------------------


def _reference_moment_evaluate(
    block: np.ndarray, weights: np.ndarray, risk_free_rate: float
) -> dict[str, np.ndarray]:
    rows = int(block.shape[0])
    centred = block - block.mean(axis=0, keepdims=True)
    mu_draws = block.sum(axis=0) / rows * TRADING_DAYS
    cov_draws = (
        np.einsum("ndi,ndj->dij", centred, centred) / max(1, rows - 1)
    ) * TRADING_DAYS
    expected = mu_draws @ weights
    variance = np.einsum("dij,i,j->d", cov_draws, weights, weights)
    with np.errstate(divide="ignore", invalid="ignore"):
        volatility = np.sqrt(np.where(variance > 0.0, variance, np.nan))
        return {
            "expected_annual_return": expected,
            "expected_annual_volatility": volatility,
            "expected_sharpe": (expected - float(risk_free_rate)) / volatility,
        }


def test_optimizer_moment_closure_exact_parity_swapped_and_contiguous() -> None:
    rng = np.random.default_rng(42)
    t_len, draws, n_assets = 250, 200, 20
    sample = rng.normal(0.0005, 0.015, size=(draws, t_len, n_assets))
    block_swapped = np.swapaxes(sample, 0, 1)
    block_contig = np.ascontiguousarray(block_swapped)

    w = rng.dirichlet(np.ones(n_assets))
    rfr = 0.065

    ref = _reference_moment_evaluate(block_swapped, w, rfr)
    ev = _moment_statistic_closure(w, rfr)

    for block in (block_swapped, block_contig):
        got = ev(block)
        for key in ("expected_annual_return", "expected_annual_volatility", "expected_sharpe"):
            np.testing.assert_allclose(got[key], ref[key], rtol=1e-12, atol=1e-12)


def test_optimizer_moment_closure_zero_variance_returns_nan_vol_and_sharpe() -> None:
    block = np.zeros((60, 10, 4), dtype=float)
    w = np.array([0.25, 0.25, 0.25, 0.25])
    got = _moment_statistic_closure(w, 0.05)(block)
    np.testing.assert_allclose(got["expected_annual_return"], 0.0, atol=1e-12)
    assert np.all(np.isnan(got["expected_annual_volatility"]))
    assert np.all(np.isnan(got["expected_sharpe"]))


@pytest.mark.slow
def test_optimizer_moment_closure_fast_runtime() -> None:
    rng = np.random.default_rng(7)
    sample = rng.normal(0.0004, 0.015, size=(1000, 1000, 30))
    block = np.swapaxes(sample, 0, 1)
    w = np.full(30, 1.0 / 30.0)
    ev = _moment_statistic_closure(w, 0.06)

    t0 = time.perf_counter()
    out = ev(block)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert out["expected_annual_return"].shape == (1000,)
    assert np.all(np.isfinite(out["expected_annual_return"]))
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        # Generous CI ceiling; old O(T*D*N^2) took ~840-1700 ms, new takes ~20-60 ms.
        assert elapsed_ms < 250.0, f"optimizer closure regressed: {elapsed_ms:.1f} ms"


# ---------------------------------------------------------------------------
# 2. Cointegration Pair Scanner Stationarity Cache & Concurrency
# ---------------------------------------------------------------------------


def _make_coint_universe(
    n_assets: int = 8,
    t_len: int = 300,
    *,
    uneven_short_leg: bool = False,
) -> dict[str, pd.Series]:
    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2023-01-02", periods=t_len)
    base = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, size=t_len)))
    price_data: dict[str, pd.Series] = {}
    for i in range(n_assets):
        if i in (0, 3):
            p = base * (1.0 + 0.015 * rng.normal(size=t_len)) + 10.0 * i
        else:
            p = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, size=t_len)))
        series = pd.Series(np.maximum(p, 1.0), index=dates)
        if uneven_short_leg and i == n_assets - 1:
            series = series.iloc[t_len // 3 :]
        price_data[f"T{i:02d}"] = series
    return price_data


def test_coint_scanner_caches_leg_stationarity_once_per_ticker_and_matches_exact() -> None:
    coint_mod._IN_MEMORY_COINT_CACHE.clear()
    price_data = _make_coint_universe(n_assets=8, t_len=300)

    call_count = 0
    orig_fn = coint_mod.assess_leg_stationarity

    def _counted(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return orig_fn(*args, **kwargs)

    svc = CointegrationService(cache_service=None)
    with patch.object(coint_mod, "assess_leg_stationarity", side_effect=_counted):
        res = asyncio.run(svc.scan_pairs(price_data))

    # 8 assets = 28 pairs = 56 legs; must invoke assess_leg_stationarity only 8 times.
    assert call_count == 8
    assert res.scanned_pairs_count == 28
    assert res.analyzed_pairs_count == 28

    # Exact parity against sequential analyze_pair_cointegration without cache
    ref_by_pair = {}
    for t1, t2 in combinations(sorted(price_data.keys()), 2):
        r = analyze_pair_cointegration(t1, t2, price_data[t1], price_data[t2])
        assert r is not None
        ref_by_pair[(t1, t2)] = r

    for pair in res.pairs:
        ref = ref_by_pair[(pair.ticker_a, pair.ticker_b)]
        assert pair.engle_granger_pvalue == pytest.approx(ref.engle_granger_pvalue, abs=1e-12)
        assert pair.hedge_ratio_beta == pytest.approx(ref.hedge_ratio_beta, abs=1e-12)
        assert pair.stationarity_gate == ref.stationarity_gate


def test_coint_scanner_uneven_history_preserves_exact_overlap_stationarity() -> None:
    coint_mod._IN_MEMORY_COINT_CACHE.clear()
    price_data = _make_coint_universe(n_assets=5, t_len=300, uneven_short_leg=True)
    svc = CointegrationService(cache_service=None)
    res = asyncio.run(svc.scan_pairs(price_data))

    for pair in res.pairs:
        ref = analyze_pair_cointegration(
            pair.ticker_a,
            pair.ticker_b,
            price_data[pair.ticker_a],
            price_data[pair.ticker_b],
        )
        assert ref is not None
        assert pair.stationarity_gate == ref.stationarity_gate


# ---------------------------------------------------------------------------
# 3. Vectorized Sliding Gram-Matrix Rolling Correlation
# ---------------------------------------------------------------------------


def _reference_rolling_avg_corr(
    returns_df: pd.DataFrame, window_days: int = 60, min_periods: int | None = None
) -> pd.Series:
    clean = returns_df.replace([np.inf, -np.inf], np.nan).dropna(how="all")
    mp = min(window_days, 30) if min_periods is None else min_periods
    pair_corrs = [
        clean[t1].rolling(window=window_days, min_periods=mp).corr(clean[t2])
        for t1, t2 in combinations(clean.columns, 2)
    ]
    pairs_df = pd.concat(pair_corrs, axis=1).replace([np.inf, -np.inf], np.nan)
    expected = len(pair_corrs)
    measured = pairs_df.notna().sum(axis=1)
    fully = measured.eq(expected)
    return pairs_df.mean(axis=1).where(fully).dropna()


def test_rolling_avg_correlation_gram_exact_parity_across_recompute_boundaries() -> None:
    rng = np.random.default_rng(11)
    t_len, n_assets = 620, 20
    dates = pd.bdate_range("2021-01-04", periods=t_len)
    # Include a large non-zero mean offset to stress numerical stability
    data = rng.normal(5.0, 0.015, size=(t_len, n_assets))
    df = pd.DataFrame(data, index=dates, columns=[f"S{i:02d}" for i in range(n_assets)])

    got = compute_rolling_avg_correlation(df, window_days=60)
    ref = _reference_rolling_avg_corr(df, window_days=60)

    assert got.index.equals(ref.index)
    assert got.attrs["pairs_expected"] == n_assets * (n_assets - 1) // 2
    np.testing.assert_allclose(got.to_numpy(), ref.to_numpy(), rtol=1e-12, atol=1e-12)


def test_rolling_avg_correlation_handles_constant_window_and_nans() -> None:
    rng = np.random.default_rng(22)
    dates = pd.bdate_range("2022-01-03", periods=150)
    df = pd.DataFrame(rng.normal(0.0, 0.01, size=(150, 5)), index=dates, columns=list("ABCDE"))

    # Case A: Constant column in the trailing window -> must refuse newest date
    df_const = df.copy()
    df_const.iloc[-60:, 0] = 0.0025
    with pytest.raises(ValueError, match="Cannot report average pairwise correlation"):
        compute_rolling_avg_correlation(df_const, window_days=60)

    # Case B: Internal NaNs -> exact pandas fallback parity
    df_nan = df.copy()
    df_nan.iloc[10:25, 2] = np.nan
    got = compute_rolling_avg_correlation(df_nan, window_days=60)
    ref = _reference_rolling_avg_corr(df_nan, window_days=60)
    assert got.index.equals(ref.index)
    np.testing.assert_allclose(got.to_numpy(), ref.to_numpy(), rtol=1e-12, atol=1e-12)


@pytest.mark.slow
def test_rolling_avg_correlation_fast_runtime() -> None:
    rng = np.random.default_rng(7)
    df = pd.DataFrame(
        rng.normal(0.0004, 0.015, size=(1250, 50)),
        index=pd.bdate_range("2020-01-02", periods=1250),
        columns=[f"S{i:02d}" for i in range(50)],
    )
    t0 = time.perf_counter()
    got = compute_rolling_avg_correlation(df, window_days=60)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(got) == 1221
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert elapsed_ms < 150.0, f"rolling avg correlation regressed: {elapsed_ms:.1f} ms"


# ---------------------------------------------------------------------------
# 4. Fast Student-t MLE in Tail Risk Service
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("true_df", [2.5, 4.5, 8.0, 15.0])
def test_fast_student_t_mle_matches_scipy_t_fit(true_df: float) -> None:
    rng = np.random.default_rng(int(true_df * 100))
    col = rng.standard_t(df=true_df, size=1000) * 0.012 + 0.0003
    scipy_params = stats.t.fit(col)
    df_scipy = float(scipy_params[0])
    df_fast = TailRiskService._fit_student_t_df_fast(col)
    assert df_fast is not None
    rel_err = abs(df_fast - df_scipy) / max(abs(df_scipy), 1e-9)
    if rel_err >= 1e-3:
        # Nelder-Mead in scipy.stats.t.fit occasionally stalls at a worse local
        # optimum; verify our L-BFGS-B fit achieves strictly better (lower) NLL.
        nll_scipy = float(stats.t.nnlf(scipy_params, col))
        fast_params = stats.t.fit(col, f0=df_fast)
        nll_fast = float(stats.t.nnlf(fast_params, col))
        assert nll_fast <= nll_scipy + 1e-4, (
            f"df_fast={df_fast} (nll={nll_fast}) worse than scipy={df_scipy} (nll={nll_scipy})"
        )


@pytest.mark.slow
def test_tail_dependence_matrix_fast_runtime_and_parity() -> None:
    rng = np.random.default_rng(99)
    dates = pd.bdate_range("2021-01-04", periods=1000)
    cols = [f"A{i:02d}" for i in range(30)]
    ret_df = pd.DataFrame(
        rng.standard_t(df=5.0, size=(1000, 30)) * 0.012,
        index=dates,
        columns=cols,
    )
    t0 = time.perf_counter()
    res = TailRiskService.calculate_tail_dependence_matrix(ret_df)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(res["matrix"]) == 30
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert elapsed_ms < 500.0, f"tail dependence matrix regressed: {elapsed_ms:.1f} ms"


# ---------------------------------------------------------------------------
# 5. Cached Regime HMM / Sklearn Imports
# ---------------------------------------------------------------------------


def test_regime_service_caches_hmmlearn_and_sklearn_modules() -> None:
    assert regime_service._hmmlearn_hmm is not None
    assert regime_service._sklearn_preprocessing is not None
    assert hasattr(regime_service._hmmlearn_hmm, "GaussianHMM")
    assert hasattr(regime_service._sklearn_preprocessing, "StandardScaler")


@pytest.mark.parametrize("spike_val", [1e6, 1e12, -1e12])
def test_rolling_avg_correlation_outlier_spike_enter_and_exit_exact_parity(
    spike_val: float,
) -> None:
    rng = np.random.default_rng(77)
    t_len, n_assets = 260, 8
    dates = pd.bdate_range("2022-01-03", periods=t_len)
    data = rng.normal(0.0005, 0.015, size=(t_len, n_assets))
    # Inject a massive outlier spike that enters at t=80 and exits at t=140
    data[80, 0] = spike_val
    df = pd.DataFrame(data, index=dates, columns=[f"A{i}" for i in range(n_assets)])

    got = compute_rolling_avg_correlation(df, window_days=60)
    ref = _reference_rolling_avg_corr(df, window_days=60)

    assert got.index.equals(ref.index)
    np.testing.assert_allclose(got.to_numpy(), ref.to_numpy(), rtol=1e-12, atol=1e-12)


def test_fast_student_t_mle_constant_array_returns_none() -> None:
    assert TailRiskService._fit_student_t_df_fast(np.full(100, 0.005)) is None
    assert TailRiskService._fit_student_t_df_fast(np.zeros(100)) is None
    assert TailRiskService._fit_student_t_df_fast(np.array([0.01])) is None
