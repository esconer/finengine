"""Regression tests for T-02 (risk-vol-tail): PSD projection, GARCH/rolling guards,
correlation stability sanitization/flat-series guard, and EVT/tail-risk fixes.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services import correlation_service, volatility_service
from app.services.analytics_engine import (
    AnalyticsEngine,
    _finite_observation_block,
    _project_nearest_psd,
)
from app.services.tail_risk_service import TailRiskService
from app.services.volatility_service import VolatilityService


# ---------------------------------------------------------------------------
# 1. AnalyticsEngine: _finite_observation_block, PSD covariance, forecast horizon
# ---------------------------------------------------------------------------


def test_finite_observation_block_non_2d_returns_3_tuple() -> None:
    """0-D and 3-D inputs must return a 3-tuple instead of crashing unpacking."""
    for bad in (np.array(3.14), np.zeros((2, 2, 2))):
        values, dropped, failure = _finite_observation_block(bad)
        assert values.shape == (0, 0)
        assert dropped == 0
        assert failure is None


def test_project_nearest_psd_fixes_indefinite_and_preserves_psd() -> None:
    """Indefinite matrices are projected to symmetric PSD; PSD matrices stay intact."""
    indef = np.array(
        [
            [1.0, -0.9, -0.9],
            [-0.9, 1.0, -0.9],
            [-0.9, -0.9, 1.0],
        ],
        dtype=float,
    )
    assert float(np.min(np.linalg.eigvalsh(indef))) < 0.0

    projected = _project_nearest_psd(indef)
    assert np.allclose(projected, projected.T)
    assert float(np.min(np.linalg.eigvalsh(projected))) >= -1e-12

    psd = np.array([[0.04, 0.01], [0.01, 0.09]], dtype=float)
    preserved = _project_nearest_psd(psd)
    assert np.array_equal(preserved, psd)


def _staggered_non_psd_returns() -> pd.DataFrame:
    """Build a 3-asset staggered return frame whose pairwise-complete cov is non-PSD."""
    rng = np.random.default_rng(7)
    n_seg = 40
    idx = pd.bdate_range("2025-01-01", periods=3 * n_seg)

    # Three disjoint pairwise overlap segments, each strongly negatively correlated (-0.95),
    # with distinct volatilities so inverse-vol weights are not in the nullspace.
    base1 = rng.normal(0.0, 0.012, size=n_seg)
    base2 = rng.normal(0.0, 0.018, size=n_seg)
    base3 = rng.normal(0.0, 0.025, size=n_seg)
    noise = lambda scale: rng.normal(0.0, scale, size=n_seg)  # noqa: E731

    a = np.full(3 * n_seg, np.nan)
    b = np.full(3 * n_seg, np.nan)
    c = np.full(3 * n_seg, np.nan)

    # Segment 0: A and B overlap with strong negative correlation
    a[:n_seg] = base1
    b[:n_seg] = -1.5 * base1 + noise(0.002)

    # Segment 1: B and C overlap with strong negative correlation
    b[n_seg : 2 * n_seg] = base2
    c[n_seg : 2 * n_seg] = -1.4 * base2 + noise(0.002)

    # Segment 2: A and C overlap with strong negative correlation
    a[2 * n_seg :] = 0.6 * base3
    c[2 * n_seg :] = -1.2 * base3 + noise(0.002)

    return pd.DataFrame({"A": a, "B": b, "C": c}, index=idx)


@pytest.mark.asyncio
async def test_non_psd_staggered_cov_projects_instead_of_empty_sizing() -> None:
    """Pairwise-complete non-PSD covariance must project to PSD and return finite vol."""
    returns = _staggered_non_psd_returns()
    raw_cov = returns.cov().to_numpy(dtype=float)
    assert float(np.min(np.linalg.eigvalsh(raw_cov))) < 0.0

    engine = AnalyticsEngine()
    vol, reason = engine._sample_covariance_volatility(returns, ["A", "B", "C"], [0.4, 0.35, 0.25])
    assert reason is None
    assert vol is not None and np.isfinite(vol) and vol >= 0.0

    # Build staggered price frame whose pct_change matches the staggered structure
    prices = pd.DataFrame(index=returns.index, columns=["A", "B", "C"], dtype=float)
    for col in ["A", "B", "C"]:
        s = returns[col]
        valid = s.dropna()
        # Reconstruct contiguous prices on valid stretches; keep NaN where missing
        p = pd.Series(np.nan, index=returns.index, dtype=float)
        level = 100.0
        prev_was_nan = True
        for dt, r in s.items():
            if pd.isna(r):
                prev_was_nan = True
            else:
                if prev_was_nan:
                    # Set prior day seed if available, else start at 100
                    p.loc[dt] = level
                    prev_was_nan = False
                else:
                    level = level * (1.0 + float(r))
                    p.loc[dt] = level
        prices[col] = p
        assert len(valid) > 0

    sizing = await engine.volatility_sizing(
        prices,
        {"A": 0.4, "B": 0.35, "C": 0.25},
        model="EWMA",
        target_volatility=0.15,
    )
    assert sizing.get("recommended_weights"), f"Unexpected empty sizing: {sizing.get('error')}"
    assert sizing["sizing_volatility"] is not None and np.isfinite(sizing["sizing_volatility"])
    assert sizing["current_volatility"] is not None and np.isfinite(sizing["current_volatility"])


@pytest.mark.asyncio
async def test_forecast_volatility_preserves_horizon_on_early_empty_and_error() -> None:
    """Early short-series and exception paths must echo the requested horizon."""
    engine = AnalyticsEngine()
    short = pd.Series(np.linspace(-0.01, 0.01, 10))
    res_short = await engine.forecast_volatility(short, model="GARCH", horizon=10)
    assert res_short["horizon"] == 10
    assert res_short["model"] == "GARCH"
    assert res_short["volatility_forecast"] is None

    res_err = await engine.forecast_volatility(None, model="EWMA", horizon=7)  # type: ignore[arg-type]
    assert res_err["horizon"] == 7
    assert res_err["model"] == "EWMA"
    assert res_err["volatility_forecast"] is None


# ---------------------------------------------------------------------------
# 2. VolatilityService: rolling min_periods < 5, GARCH constant & non-finite guards
# ---------------------------------------------------------------------------


def test_rolling_realized_volatility_small_window_does_not_raise() -> None:
    """window < 5 with min_periods=None must clamp min_periods <= window."""
    rng = np.random.default_rng(11)
    s = pd.Series(rng.normal(0.0, 0.015, 30))
    for w in (2, 3, 4):
        vol = VolatilityService.calculate_rolling_realized_volatility(s, window=w)
        assert not vol.empty
        assert np.isfinite(vol.to_numpy()).all()
        assert (vol >= 0.0).all()


def test_garch_constant_nonzero_returns_does_not_fabricate_vol() -> None:
    """Constant non-zero returns [0.005]*100 have zero dispersion and must report 0.0 vol."""
    const_pos = pd.Series([0.005] * 100)
    res = VolatilityService.forecast_garch_volatility(const_pos, horizon=21)
    assert res["annualized_vol"] == 0.0
    assert res["horizon"] is None
    assert res["params"].get("fallback") is True
    assert res["params"].get("reason") == "zero_dispersion"

    const_zero = pd.Series([0.0] * 100)
    res_z = VolatilityService.forecast_garch_volatility(const_zero, horizon=21)
    assert res_z["annualized_vol"] == 0.0


def test_garch_non_finite_variance_and_non_convergence_fallback_to_ewma(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NaN forecast variance or convergence_flag != 0 must fall back to EWMA, not 0.0."""
    rng = np.random.default_rng(42)
    rets = pd.Series(rng.normal(0.0, 0.015, 80))

    class _FakeNanModel:
        def fit(self, **kwargs):
            return SimpleNamespace(
                convergence_flag=0,
                params={"omega": 0.01, "alpha[1]": 0.05, "beta[1]": 0.9},
                forecast=lambda **fk: SimpleNamespace(
                    variance=pd.DataFrame([[float("nan")] * 5])
                ),
            )

    monkeypatch.setattr(volatility_service, "arch_model", lambda *a, **k: _FakeNanModel())
    res_nan = VolatilityService.forecast_garch_volatility(rets, horizon=5)
    assert res_nan["model"] == "EWMA"
    assert res_nan["horizon"] is None
    assert res_nan["params"]["fallback"] is True
    assert res_nan["annualized_vol"] > 0.0

    class _FakeUnconvergedModel:
        def fit(self, **kwargs):
            return SimpleNamespace(
                convergence_flag=4,
                params={"omega": 0.01, "alpha[1]": 0.05, "beta[1]": 0.9},
                forecast=lambda **fk: SimpleNamespace(variance=pd.DataFrame([[1.0] * 5])),
            )

    monkeypatch.setattr(volatility_service, "arch_model", lambda *a, **k: _FakeUnconvergedModel())
    res_unconv = VolatilityService.forecast_garch_volatility(rets, horizon=5)
    assert res_unconv["model"] == "EWMA"
    assert res_unconv["horizon"] is None
    assert res_unconv["params"]["fallback"] is True


# ---------------------------------------------------------------------------
# 3. CorrelationService: inf sanitization and constant correlation series guard
# ---------------------------------------------------------------------------


def test_correlation_service_sanitizes_inf_values() -> None:
    """Inf/-Inf values in returns must be converted to NaN rather than corrupting results."""
    rng = np.random.default_rng(19)
    idx = pd.bdate_range("2024-01-01", periods=120)
    a = rng.normal(0.0, 0.01, 120)
    b = 0.6 * a + rng.normal(0.0, 0.01, 120)
    df = pd.DataFrame({"A": a, "B": b}, index=idx)
    df.iloc[10, 0] = np.inf
    df.iloc[20, 1] = -np.inf

    series = correlation_service.compute_rolling_avg_correlation(df, window_days=60, min_periods=30)
    assert not series.empty
    assert np.isfinite(series.to_numpy()).all()

    resp = correlation_service.analyze_correlation_stability(df, window_days=60, min_periods=30)
    assert np.isfinite(resp.current_avg_correlation)


def test_correlation_flat_series_is_normal_while_step_change_triggers_critical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Constant/near-constant correlation series must be NORMAL/False; step breaks stay CRITICAL/True."""
    idx = pd.bdate_range("2024-01-01", periods=120)
    stub_df = pd.DataFrame({"A": np.full(120, 0.01), "B": np.full(120, 0.01)}, index=idx)

    for flat_vals in (np.full(120, 0.90), 0.50 + np.linspace(0.0, 5e-13, 120)):
        flat_series = pd.Series(flat_vals, index=idx)
        monkeypatch.setattr(
            correlation_service,
            "compute_rolling_avg_correlation",
            lambda *a, _s=flat_series, **k: _s,
        )
        res = correlation_service.analyze_correlation_stability(stub_df, window_days=30)
        assert res.is_regime_break is False
        assert res.alert_level == "NORMAL"
        assert res.alert_direction == "within_band"

    step_series = pd.Series([0.30] * 99 + [0.85] * 21, index=idx)
    monkeypatch.setattr(
        correlation_service,
        "compute_rolling_avg_correlation",
        lambda *a, **k: step_series,
    )
    res_break = correlation_service.analyze_correlation_stability(stub_df, window_days=30)
    assert res_break.is_regime_break is True
    assert res_break.alert_level == "CRITICAL"
    assert res_break.alert_direction == "upper_tail_critical"


def test_evt_gpd_shape_xi_basis_reflects_whether_clip_applied() -> None:
    """gpd_shape_xi_basis must be 'raw_mle' when gpd_shape_constrained=False."""
    r = pd.Series(np.random.default_rng(2).normal(0.0005, 0.02, 520))
    res = TailRiskService.calculate_evt_pot_var_es(r, confidence_level=0.99, threshold_quantile=0.95)
    assert res["model_fitted"] is True
    assert res["gpd_shape_constrained"] is False
    assert res["gpd_shape_xi_basis"] == "raw_mle"


def test_tail_dependence_matrix_guards_constant_column() -> None:
    """A constant column must not crash stats.t.fit and marks pairs with it unmeasurable."""
    rng = np.random.default_rng(5)
    idx = pd.bdate_range("2025-01-01", periods=100)
    df = pd.DataFrame(
        {
            "A": rng.normal(0.0, 0.015, 100),
            "B": rng.normal(0.0, 0.015, 100),
            "CONST": np.full(100, 0.005),
        },
        index=idx,
    )
    res = TailRiskService.calculate_tail_dependence_matrix(df)
    unmeasurable_pairs = {tuple(p["pair"]) for p in res["unmeasurable_pairs"]}
    assert ("A", "CONST") in unmeasurable_pairs
    assert ("B", "CONST") in unmeasurable_pairs
    assert ("A", "B") not in unmeasurable_pairs


def test_full_tail_risk_suite_enforces_full_basket_coverage() -> None:
    """Partial-basket dates (NaN in a positive-weight leg) must be dropped, not renormalised."""
    rng = np.random.default_rng(123)
    idx = pd.bdate_range("2024-01-01", periods=150)
    df = pd.DataFrame(
        {
            "A": rng.normal(0.0002, 0.015, 150),
            "B": rng.normal(0.0002, 0.015, 150),
        },
        index=idx,
    )
    # First 40 rows missing leg B -> only 110 full-basket rows remain
    df.iloc[:40, 1] = np.nan

    suite = TailRiskService.calculate_full_tail_risk_suite(df, {"A": 0.5, "B": 0.5})
    assert suite["evt_var"]["total_observations"] == 110
