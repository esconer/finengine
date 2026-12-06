"""Tests for W3-COPULA-HAC: Kendall-tau rank-invariant Student-t copula & Ledoit-Wolf HAC Sharpe SE."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from app.services import rust_accel
from app.services.analytics_engine import AnalyticsEngine, compute_hac_sharpe_se
from app.services.tail_risk_service import (
    TAIL_DEPENDENCE_NON_FINITE_LEG,
    TAIL_DEPENDENCE_ZERO_DISPERSION,
    TailRiskService,
)


# ---------------------------------------------------------------------------
# 1. kendall_tau_corr_matrix wrapper & SciPy parity
# ---------------------------------------------------------------------------


def test_kendall_tau_corr_matrix_matches_scipy_with_ties_and_non_finite():
    rng = np.random.default_rng(20261205)
    t_obs = 120
    x = rng.normal(0.0, 0.02, size=t_obs)
    y = 0.7 * x + rng.normal(0.0, 0.015, size=t_obs)
    # Introduce heavy ties in z
    z = np.round(0.4 * x - 0.5 * y, 2)
    const_col = np.full(t_obs, 0.004)
    # Add NaN and Inf entries
    w = -0.6 * x + rng.normal(0.0, 0.01, size=t_obs)
    w[3] = np.nan
    w[17] = np.inf
    x_with_nan = x.copy()
    x_with_nan[10] = np.nan

    mat = np.column_stack([x_with_nan, y, z, const_col, w])
    corr = rust_accel.kendall_tau_corr_matrix(mat)

    assert corr.shape == (5, 5)
    # Diagonal: 1.0 for non-constant columns, NaN for constant column
    for idx in (0, 1, 2, 4):
        assert np.isclose(corr[idx, idx], 1.0, atol=1e-12)
    assert np.isnan(corr[3, 3])
    # Constant column off-diagonals must all be NaN
    assert np.all(np.isnan(corr[3, :]))
    assert np.all(np.isnan(corr[:, 3]))

    # Exact symmetry & parity with scipy.stats.kendalltau -> sin(pi/2 * tau)
    for i in range(5):
        for j in range(i + 1, 5):
            if i == 3 or j == 3:
                assert np.isnan(corr[i, j])
                continue
            a = mat[:, i]
            b = mat[:, j]
            mask = np.isfinite(a) & np.isfinite(b)
            tau, _ = stats.kendalltau(a[mask], b[mask], variant="b")
            expected = float(np.clip(np.sin(0.5 * np.pi * tau), -1.0, 1.0))
            assert np.isclose(corr[i, j], expected, atol=1e-12), f"pair ({i},{j}): {corr[i,j]} != {expected}"
            assert np.isclose(corr[j, i], expected, atol=1e-12)


def test_kendall_tau_corr_matrix_rank_invariance_and_edge_cases():
    x = np.linspace(-2.0, 2.0, 60)
    y_mono_pos = np.exp(x)
    y_mono_neg = -(x**3) - x

    mat = np.column_stack([x, y_mono_pos, y_mono_neg])
    corr = rust_accel.kendall_tau_corr_matrix(mat)
    assert np.isclose(corr[0, 1], 1.0, atol=1e-12)
    assert np.isclose(corr[0, 2], -1.0, atol=1e-12)
    assert np.isclose(corr[1, 2], -1.0, atol=1e-12)

    # Empty columns
    empty = rust_accel.kendall_tau_corr_matrix(np.empty((10, 0)))
    assert empty.shape == (0, 0)

    # Fewer than 2 observations -> all NaN
    short = rust_accel.kendall_tau_corr_matrix(np.array([[0.01, 0.02]]))
    assert short.shape == (2, 2)
    assert np.all(np.isnan(short))


# ---------------------------------------------------------------------------
# 2. TailRiskService opt-in corr_method="kendall" + backward compat
# ---------------------------------------------------------------------------


def test_tail_risk_service_kendall_rank_invariance_and_pearson_default():
    rng = np.random.default_rng(42)
    n = 300
    base = rng.standard_t(df=4.0, size=n) * 0.015
    noise = rng.standard_t(df=4.0, size=n) * 0.008
    a = base
    b = 0.8 * base + noise
    # Strictly increasing nonlinear warp of b: changes Pearson, leaves Kendall rho_t invariant!
    b_warped = np.sinh(40.0 * b)

    # Default corr_method must remain "pearson"
    lam_def, rho_def, nu_def, reason_def = TailRiskService.calculate_bivariate_tail_dependence(
        a, b, marginal_df_a=4.0, marginal_df_b=4.0
    )
    lam_p, rho_p, nu_p, reason_p = TailRiskService.calculate_bivariate_tail_dependence(
        a, b, marginal_df_a=4.0, marginal_df_b=4.0, corr_method="pearson"
    )
    assert reason_def is None and reason_p is None
    assert lam_def == lam_p and rho_def == rho_p and nu_def == nu_p

    # Pearson changes under nonlinear warp
    _, rho_p_warp, _, _ = TailRiskService.calculate_bivariate_tail_dependence(
        a, b_warped, marginal_df_a=4.0, marginal_df_b=4.0, corr_method="pearson"
    )
    assert abs(rho_p - rho_p_warp) > 0.02

    # Kendall rho_t and lambda_L are strictly invariant under monotonic warp!
    lam_k, rho_k, nu_k, reason_k = TailRiskService.calculate_bivariate_tail_dependence(
        a, b, marginal_df_a=4.0, marginal_df_b=4.0, corr_method="kendall"
    )
    lam_k_warp, rho_k_warp, nu_k_warp, reason_k_warp = (
        TailRiskService.calculate_bivariate_tail_dependence(
            a, b_warped, marginal_df_a=4.0, marginal_df_b=4.0, corr_method="kendall"
        )
    )
    assert reason_k is None and reason_k_warp is None
    assert np.isclose(rho_k, rho_k_warp, atol=1e-12)
    assert np.isclose(lam_k, lam_k_warp, atol=1e-12)
    assert nu_k == nu_k_warp

    # Matrix API parity & opt-in corr_method="kendall"
    df_orig = pd.DataFrame({"A": a, "B": b, "C": -0.5 * a + noise})
    res_p = TailRiskService.calculate_tail_dependence_matrix(df_orig)
    res_p_explicit = TailRiskService.calculate_tail_dependence_matrix(
        df_orig, corr_method="pearson"
    )
    assert res_p["matrix"] == res_p_explicit["matrix"]

    res_k = TailRiskService.calculate_tail_dependence_matrix(df_orig, corr_method="kendall")
    assert res_k["tickers"] == ["A", "B", "C"]
    assert res_k["unmeasurable_pairs"] == []
    assert len(res_k["matrix"]) == 3
    assert res_k["matrix"][0][0] == 1.0
    assert res_k["matrix"][0][1] == res_k["matrix"][1][0]
    assert 0.0 < res_k["matrix"][0][1] < 1.0

    # Invalid corr_method raises ValueError
    with pytest.raises(ValueError, match="corr_method"):
        TailRiskService.calculate_bivariate_tail_dependence(a, b, corr_method="spearman")
    with pytest.raises(ValueError, match="corr_method"):
        TailRiskService.calculate_tail_dependence_matrix(df_orig, corr_method="spearman")


def test_tail_risk_service_kendall_preserves_refusal_priority():
    rng = np.random.default_rng(7)
    n = 80
    good = rng.normal(0.0, 0.01, size=n)
    const = np.full(n, 0.004)
    inf_leg = rng.normal(0.0, 0.01, size=n)
    inf_leg[10] = np.inf

    # Constant leg -> zero_dispersion_leg
    lam, rho, _, reason = TailRiskService.calculate_bivariate_tail_dependence(
        good, const, marginal_df_a=5.0, marginal_df_b=5.0, corr_method="kendall"
    )
    assert lam is None and rho is None and reason == TAIL_DEPENDENCE_ZERO_DISPERSION

    # Non-finite leg -> non_finite_leg (beats zero_dispersion_leg)
    lam2, rho2, _, reason2 = TailRiskService.calculate_bivariate_tail_dependence(
        const, inf_leg, marginal_df_a=5.0, marginal_df_b=5.0, corr_method="kendall"
    )
    assert lam2 is None and rho2 is None and reason2 == TAIL_DEPENDENCE_NON_FINITE_LEG

    # Matrix refusal priority
    df = pd.DataFrame({"GOOD": good, "CONST": const, "INF": inf_leg})
    res = TailRiskService.calculate_tail_dependence_matrix(df, corr_method="kendall")
    reasons = {tuple(item["pair"]): item["reason"] for item in res["unmeasurable_pairs"]}
    assert reasons[("GOOD", "CONST")] == TAIL_DEPENDENCE_ZERO_DISPERSION
    assert reasons[("GOOD", "INF")] == TAIL_DEPENDENCE_NON_FINITE_LEG
    assert reasons[("CONST", "INF")] == TAIL_DEPENDENCE_NON_FINITE_LEG
    assert res["matrix"][0][1] is None
    assert res["matrix"][0][2] is None


# ---------------------------------------------------------------------------
# 3. Lo (2002) / Ledoit-Wolf (2008) Analytical HAC Sharpe SE
# ---------------------------------------------------------------------------


def test_hac_sharpe_se_matches_lo_2002_on_iid_normal():
    rng = np.random.default_rng(2026)
    t_obs = 20_000
    returns = rng.normal(loc=0.0005, scale=0.01, size=t_obs)
    rf = 0.02

    res = compute_hac_sharpe_se(returns, risk_free_rate=rf)
    assert res["method"] == "ledoit_wolf_2008_hac"
    assert res["lags"] is not None and res["lags"] >= 1

    # Independent Lo (2002) i.i.d. Normal analytical formula
    daily_rf = rf / 252.0
    mean_ex = float(np.mean(returns)) - daily_rf
    std_d = float(np.std(returns, ddof=1))
    sr_daily = mean_ex / std_d
    sr_ann = sr_daily * np.sqrt(252.0)
    lo_iid_se = float(np.sqrt((1.0 + 0.5 * sr_daily**2) / t_obs) * np.sqrt(252.0))

    assert np.isclose(res["sharpe_ratio"], sr_ann, rtol=1e-12)
    # On T=20,000 i.i.d. Normal returns, Ledoit-Wolf HAC SE must closely match Lo (2002) i.i.d. SE
    assert abs(res["hac_se"] - lo_iid_se) / lo_iid_se < 0.05
    # Symmetric 95% CI
    z95 = stats.norm.ppf(0.975)
    assert np.isclose(res["ci_95_low"], res["sharpe_ratio"] - z95 * res["hac_se"], atol=1e-12)
    assert np.isclose(res["ci_95_high"], res["sharpe_ratio"] + z95 * res["hac_se"], atol=1e-12)
    # Staticmethod alias on AnalyticsEngine produces identical output
    assert AnalyticsEngine.compute_hac_sharpe_se(returns, risk_free_rate=rf) == res


def test_hac_sharpe_se_inflates_for_positive_ar1_autocorrelation():
    rng = np.random.default_rng(99)
    t_obs = 4000
    phi = 0.5
    eps = rng.normal(0.0, 0.01, size=t_obs)
    r = np.empty(t_obs, dtype=np.float64)
    r[0] = 0.0005 + eps[0]
    for t in range(1, t_obs):
        r[t] = 0.0005 * (1.0 - phi) + phi * r[t - 1] + eps[t]

    res_hac = compute_hac_sharpe_se(r, risk_free_rate=0.02)
    daily_rf = 0.02 / 252.0
    sr_daily = (float(np.mean(r)) - daily_rf) / float(np.std(r, ddof=1))
    iid_se = float(np.sqrt((1.0 + 0.5 * sr_daily**2) / t_obs) * np.sqrt(252.0))

    # For AR(1) with phi=0.5, long-run variance factor is ~ (1+phi)/(1-phi) = 3 -> SE ratio ~ sqrt(3) ~ 1.73
    assert res_hac["hac_se"] > iid_se * 1.35
    # With max_lags=0 (no autocorrelation adjustment), SE must be strictly smaller than positive-lag HAC SE
    res_lag0 = compute_hac_sharpe_se(r, risk_free_rate=0.02, max_lags=0)
    assert res_lag0["lags"] == 0
    assert res_hac["hac_se"] > res_lag0["hac_se"] * 1.35


def test_hac_sharpe_se_handles_short_constant_and_non_finite_cleanly():
    for bad in (
        [],
        [0.01, -0.01, 0.02, -0.02, 0.01],  # < 10 observations
        [0.002] * 50,  # constant series
        [np.nan] * 20,  # all non-finite
    ):
        res = compute_hac_sharpe_se(bad, risk_free_rate=0.02)
        assert res == {
            "sharpe_ratio": None,
            "hac_se": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "lags": None,
            "method": "ledoit_wolf_2008_hac",
        }

    # Negative max_lags rejected
    with pytest.raises(ValueError, match="max_lags"):
        compute_hac_sharpe_se(np.linspace(-0.01, 0.01, 30), max_lags=-1)
