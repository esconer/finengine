"""Regression tests for every mathematical accuracy bug fixed during the FinEngine backend audit."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from app.services import rust_accel
from app.services.analytics_engine import (
    AnalyticsEngine,
    market_model_witness,
    pairwise_average_correlation_statistics,
)
from app.services.benchmark_service import _close_series
from app.services.indicators_service import _compute_sync
from app.services.ledger_service import _solve_xirr_rate
from app.services.market_data_gateway import MarketDataGateway, _compute_max_pain
from app.services.monte_carlo_service import _simulate_student_t
from app.services.tail_risk_service import TailRiskService
from app.services.volatility_service import VolatilityService


# 1. XIRR same-day offsetting cash flows (Rust + Python fallback)
def test_xirr_same_day_offsetting_cash_flows_refused():
    # Identically zero net cash flows on every date -> no unique root
    assert rust_accel.compute_xirr([100.0, -100.0, 50.0, -50.0], [0.0, 0.0, 365.0, 365.0]) is None
    assert rust_accel.compute_xirr([100.0, -100.0, 50.0, -50.0], [0.0, 0.0, 365.0, 365.0], force_python=True) is None
    # Huge offsetting flows on day 0 + single positive flow on day 365 -> no sign change -> no root
    assert rust_accel.compute_xirr([-1e12, 1e12, 1.0], [0.0, 0.0, 365.0]) is None
    assert rust_accel.compute_xirr([-1e12, 1e12, 1.0], [0.0, 0.0, 365.0], force_python=True) is None
    # Netted non-zero same-day flows still compute exact XIRR (-100 net on day 0, +120 on day 365 -> 20%)
    r_rs = rust_accel.compute_xirr([-150.0, 50.0, 120.0], [0.0, 0.0, 365.0])
    r_py = rust_accel.compute_xirr([-150.0, 50.0, 120.0], [0.0, 0.0, 365.0], force_python=True)
    assert r_rs == pytest.approx(0.20, abs=1e-12)
    assert r_py == pytest.approx(0.20, abs=1e-12)


# 2. Student-t copula lambda_L continuity at rho=0.999 & per-marginal nu clipping
def test_student_t_copula_exact_lambda_and_marginal_nu_clipping():
    rng = np.random.default_rng(7)
    x = rng.normal(0.0, 0.01, size=500)
    # Construct y with correlation ~0.9992 (previously snapped to 1.0 with +0.098 error)
    y = x + rng.normal(0.0, 0.0004, size=500)
    lam, rho, nu, reason = TailRiskService.calculate_bivariate_tail_dependence(
        x, y, marginal_df_a=1e8, marginal_df_b=3.0
    )
    assert reason is None
    # Per-marginal clipping: clip(1e8)->30.0, clip(3.0)->3.0 => avg = 16.5 (NOT 30.0)
    assert nu == pytest.approx(16.5, abs=1e-12)
    assert rho is not None and 0.998 < rho < 0.9999
    expected_lam = float(2.0 * stats.t.cdf(-np.sqrt(((nu + 1.0) * (1.0 - rho)) / (1.0 + rho)), df=nu + 1.0))
    assert lam == pytest.approx(expected_lam, abs=1e-12)
    assert lam < 0.99  # Must NOT jump discontinuously to 1.0

    # Rust vs Python parity on exact same inputs
    ret = np.column_stack([x, y])
    _, recs_rs = rust_accel.bivariate_tail_dependence_matrix(ret, [1e8, 3.0])
    _, recs_py = rust_accel.bivariate_tail_dependence_matrix(ret, [1e8, 3.0], force_python=True)
    assert recs_rs[0]["degrees_of_freedom"] == pytest.approx(16.5, abs=1e-12)
    assert recs_rs[0]["lower_tail_lambda"] == pytest.approx(lam, abs=1e-12)
    assert recs_py[0]["lower_tail_lambda"] == pytest.approx(lam, abs=1e-12)


# 3. POT-GPD ratio >= 1.0 guard and NaN-free unconstrained fields
def test_pot_gpd_ratio_guard_and_no_nan_leak():
    # 970 zeros + 30 losses => n_u/n = 0.03 < alpha=0.04 (ratio = 1.333 >= 1.0)
    rng = np.random.default_rng(11)
    returns = np.concatenate([np.zeros(970), -rng.uniform(0.01, 0.10, size=30)])
    out = TailRiskService.calculate_evt_pot_var_es(
        returns, confidence_level=0.96, threshold_quantile=0.95
    )
    # Must not report a positive gain as VaR, and must not leak NaN
    for k in ("evt_pot_var_unconstrained", "evt_pot_es_unconstrained"):
        v = out.get(k)
        assert v is None or (isinstance(v, float) and math.isfinite(v) and v <= 0.0)


# 4. Student-t Monte Carlo winsorized variance preservation
def test_student_t_mc_preserves_variance_at_low_df():
    rng = np.random.default_rng(42)
    daily = rng.normal(0.0005, 0.015, size=252)
    target_std = float(daily.std(ddof=1))
    paths, _ = _simulate_student_t(
        mu_annual=float(daily.mean() * 252.0),
        sigma_annual=float(target_std * np.sqrt(252.0)),
        daily_returns=daily,
        initial_value=100.0,
        horizon_years=1.0,
        num_paths=2000,
        rng=rng,
        fit_params=(2.1, 0.0, 0.01),
    )
    sim_rets = np.diff(paths, axis=1) / paths[:, :-1]
    realized_std = float(sim_rets.std(ddof=1))
    # Previously collapsed by -46% (realized_std ~ 0.008); now matches target_std within MC noise
    assert abs(realized_std - target_std) / target_std < 0.08


# 5. GARCH(1,1) omega scaling & annualization_factor
def test_garch_omega_unscaled_and_honors_annualization_factor():
    rng = np.random.default_rng(99)
    r = rng.normal(0.0003, 0.015, size=500)
    res_daily = VolatilityService.forecast_garch_volatility(r, horizon=21, annualization_factor=np.sqrt(252.0))
    res_weekly = VolatilityService.forecast_garch_volatility(r, horizon=21, annualization_factor=np.sqrt(52.0))
    if res_daily["model"] == "GARCH(1,1)":
        assert res_daily["params"]["omega"] < 1e-2  # Properly divided by 100^2 (not ~0.01+)
        assert res_weekly["annualized_vol"] == pytest.approx(
            res_daily["annualized_vol"] * np.sqrt(52.0 / 252.0), rel=1e-6
        )


# 6. Indicators MFI/VWMA/ATR NaN safety
def test_indicators_nan_safe_mfi_vwma_atr():
    n = 30
    close = np.linspace(101.0, 130.0, n)
    df = pd.DataFrame({
        "Date": pd.bdate_range("2025-01-01", periods=n),
        "Open": close - 1.0,
        "High": close + 2.0,
        "Low": close - 2.0,
        "Close": close,
        "Volume": np.full(n, 1000.0),
    })
    df_nan_vol = df.copy()
    df_nan_vol.loc[5, "Volume"] = np.nan
    out_mfi = _compute_sync(df_nan_vol, ["mfi"])
    # Bar 25 is > 14 bars after the NaN at bar 5 -> must recover to 100.0 (NOT stuck at 50.0)
    assert out_mfi["mfi"].iloc[25] == pytest.approx(100.0, abs=1e-6)

    df_nan_high = df.copy()
    df_nan_high.loc[15, "High"] = np.nan
    out_vwma = _compute_sync(df_nan_high, ["vwma"])
    # Bar 15 must be NaN because High is required for Typical Price VWMA
    assert pd.isna(out_vwma["vwma"].iloc[15])

    df_const_range = df.copy()
    df_const_range["High"] = 102.0
    df_const_range["Low"] = 98.0
    df_const_range["Close"] = 100.0
    df_const_range.loc[15, "Close"] = np.nan
    out_atr = _compute_sync(df_const_range, ["atr"])
    # True range on all valid bars is 4.0 -> ATR at bar 17 must stay 4.0 (no TR=0.0 injection)
    assert out_atr["atr"].iloc[17] == pytest.approx(4.0, abs=1e-6)


# 7. Benchmark _close_series preserves NaN gaps
def test_benchmark_close_series_preserves_nan_gaps():
    df = pd.DataFrame({
        "Date": ["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-06"],
        "Close": [100.0, np.nan, 110.0, 112.2],
    })
    s = _close_series(df)
    assert s is not None
    assert len(s) == 4
    rets = s.pct_change(fill_method=None).dropna()
    # 2025-01-03 must NOT get a bridged 2-day 10% return; only 2025-01-06 (2%) survives
    assert len(rets) == 1
    assert rets.iloc[0] == pytest.approx(0.02, abs=1e-12)


# 8. AnalyticsEngine: constant-series correlation cancellation, market_model_witness, var_clipped_by_bounds, stress_test, len==1 vol
def test_analytics_engine_math_fixes():
    # 8a. Constant-series correlation cancellation must return NaN, NOT -1.0 or +0.9286
    const_block = np.full((60, 1, 2), 0.001, dtype=float)
    fn = pairwise_average_correlation_statistics()["avg_pairwise_correlation"]
    res = fn(const_block)
    assert np.isnan(res[0])

    # 8b. market_model_witness uses each draw's own benchmark column
    rng = np.random.default_rng(5)
    b0 = rng.normal(0.0, 0.01, size=50)
    b1 = rng.normal(0.0, 0.01, size=50)
    block = np.stack([
        np.column_stack([1.5 * b0, b0]),
        np.column_stack([0.5 * b1, b1]),
    ], axis=1)  # shape (50, 2, 2)
    betas = market_model_witness()["beta"](block)
    assert betas[0] == pytest.approx(1.5, abs=1e-10)
    assert betas[1] == pytest.approx(0.5, abs=1e-10)

    # 8c. var_clipped_by_bounds detects actual clipping
    disc = AnalyticsEngine._tail_measure_disclosure(
        return_space_vol=0.80,
        var_forecast=-0.99,
        cvar_forecast=-0.99,
        horizon=21,
        var_clip_high=-0.001,
    )
    assert disc["var_clipped_by_bounds"] is True

    # 8d. annual_volatility is None (not 0.0) when len(returns) == 1
    ae = AnalyticsEngine()
    m = ae._calculate_basic_metrics(pd.Series([0.01]))
    assert m["annual_volatility"] is None

    # 8e. _calculate_return_distribution returns None on constant series
    rd = ae._calculate_return_distribution(pd.Series([0.01] * 20))
    assert rd["skewness"] is None and rd["kurtosis"] is None


# 9. Max Pain zero-OI guard
def test_max_pain_zero_oi_returns_none():
    chain = [
        {"strike": 22000.0, "option_type": "CE", "open_interest": 0.0},
        {"strike": 22500.0, "option_type": "PE", "open_interest": 0.0},
    ]
    assert _compute_max_pain(chain) is None


# 10. Nifty 1D Rate calendar-day compounding (Monday 3-day accrual)
@pytest.mark.asyncio
async def test_risk_free_rate_calendar_day_compounding():
    true_rf = 0.065
    # Friday -> Monday (3 calendar days accrual)
    r_monday = (1.0 + true_rf) ** (3.0 / 365.0) - 1.0
    factors = pd.DataFrame(
        {"RF": [0.00017254, r_monday]},
        index=pd.to_datetime(["2026-01-02", "2026-01-05"]),
    )

    class _FakeLake:
        has_local = True
        def factor_returns(self):
            return factors

    with patch.object(MarketDataGateway, "_lake", return_value=_FakeLake()):
        ann = await MarketDataGateway.get_latest_risk_free_rate()
    assert ann == pytest.approx(true_rf, abs=1e-5)


# 11. Ledger XIRR closest-to-zero root selection
def test_ledger_xirr_picks_closest_to_zero_root():
    # Two roots: r1 = -0.5, r2 = +0.2 => closest to 0 is +0.2
    # Construct cash flows: f(r) = -(1+r)^0 + a*(1+r)^-1 - b*(1+r)^-2
    # With roots u1 = 1/(1-0.5)=2.0, u2 = 1/(1+0.2)=5/6:
    # (u - 2)(u - 5/6) = u^2 - (17/6)u + 5/3 => cf0=5/3, cf1=-17/6, cf2=1.0
    d0 = date(2024, 1, 1)
    flows = [
        (d0, 5.0 / 3.0),
        (d0 + timedelta(days=365), -17.0 / 6.0),
        (d0 + timedelta(days=730), 1.0),
    ]
    # Direct test of solver convergence to +0.2 (closest to 0)
    rate = _solve_xirr_rate(flows)
    assert rate == pytest.approx(0.20, abs=1e-8)
