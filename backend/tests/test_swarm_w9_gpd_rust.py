"""Wave 9 tests for Rust GPD MLE kernel (`fit_gpd_mle`) and TailRiskService integration."""

from __future__ import annotations

import math
import os
import time

import numpy as np
import pytest
from scipy import stats

from app.services import rust_accel
from app.services.tail_risk_service import TailRiskService


@pytest.mark.parametrize(
    "xi_true,scale_true,seed",
    [
        (0.45, 0.020, 101),  # heavy tail
        (0.20, 0.015, 102),  # moderate heavy tail
        (0.00, 0.012, 103),  # exponential tail
        (-0.15, 0.018, 104),  # mildly bounded tail
        (-0.35, 0.025, 105),  # strongly bounded tail
    ],
)
def test_fit_gpd_mle_parity_with_scipy(xi_true: float, scale_true: float, seed: int) -> None:
    """Rust Grimshaw GPD MLE matches scipy.stats.genpareto.fit(floc=0.0) within 1e-4."""
    assert rust_accel.is_rust_available(), "finengine_core Rust extension must be built"
    rng = np.random.default_rng(seed)
    exceedances = stats.genpareto.rvs(xi_true, loc=0.0, scale=scale_true, size=300, random_state=rng)

    xi_rust, beta_rust, converged = rust_accel.fit_gpd_mle(exceedances)
    c_scipy, _loc_scipy, scale_scipy = stats.genpareto.fit(exceedances, floc=0.0)

    assert converged is True
    assert math.isfinite(xi_rust) and math.isfinite(beta_rust) and beta_rust > 0.0
    assert 1.0 + xi_rust * float(np.max(exceedances)) / beta_rust > 0.0

    assert abs(xi_rust - float(c_scipy)) < 1e-4, (
        f"xi mismatch for true={xi_true}: rust={xi_rust} vs scipy={c_scipy}"
    )
    assert abs(beta_rust - float(scale_scipy)) / float(scale_scipy) < 1e-4, (
        f"beta mismatch for true={xi_true}: rust={beta_rust} vs scipy={scale_scipy}"
    )


def test_fit_gpd_mle_edge_cases_and_guards() -> None:
    """Empty, short, constant, negative, and non-finite inputs return converged=False without panics."""
    invalid_inputs = [
        [],
        [0.01],
        [0.02, 0.02, 0.02, 0.02],
        [0.0, 0.0, 0.0, 0.0],
        [0.01, float("nan"), 0.02, 0.03],
        [0.01, float("inf"), 0.02, 0.03],
        [0.01, float("-inf"), 0.02, 0.03],
        [-0.005, 0.01, 0.02, 0.03],
    ]
    for arr in invalid_inputs:
        xi, beta, conv = rust_accel.fit_gpd_mle(arr)
        assert conv is False, f"expected converged=False for {arr}"
        assert math.isnan(xi) and math.isnan(beta)

        xi_py, beta_py, conv_py = rust_accel.fit_gpd_mle(arr, force_python=True)
        assert conv_py is False
        assert math.isnan(xi_py) and math.isnan(beta_py)


def test_fit_gpd_mle_tail_risk_service_integration_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TailRiskService.calculate_evt_pot_var_es uses Rust GPD MLE and falls back cleanly on non-convergence."""
    rng = np.random.default_rng(20261205)
    # Heavy-tailed Student-t daily returns
    returns = stats.t.rvs(df=4.0, loc=0.0003, scale=0.012, size=1000, random_state=rng)

    res_rust = TailRiskService.calculate_evt_pot_var_es(
        returns, confidence_level=0.99, threshold_quantile=0.95
    )
    assert res_rust["model_fitted"] is True
    assert res_rust["gpd_shape_xi_raw"] is not None
    assert res_rust["gpd_scale_beta_raw"] is not None

    # Force fallback via non-converged Rust result and compare
    monkeypatch.setattr(
        rust_accel, "fit_gpd_mle", lambda _exc, **_kw: (float("nan"), float("nan"), False)
    )
    res_fallback = TailRiskService.calculate_evt_pot_var_es(
        returns, confidence_level=0.99, threshold_quantile=0.95
    )
    assert res_fallback["model_fitted"] is True
    assert abs(res_rust["gpd_shape_xi_raw"] - res_fallback["gpd_shape_xi_raw"]) < 1e-4
    assert (
        abs(res_rust["gpd_scale_beta_raw"] - res_fallback["gpd_scale_beta_raw"])
        / res_fallback["gpd_scale_beta_raw"]
        < 1e-4
    )
    assert abs(res_rust["evt_pot_var_99"] - res_fallback["evt_pot_var_99"]) < 1e-4
    assert abs(res_rust["evt_pot_es_99"] - res_fallback["evt_pot_es_99"]) < 1e-4


@pytest.mark.slow
def test_fit_gpd_mle_benchmark_faster_than_scipy() -> None:
    """Rust GPD MLE is materially faster than scipy.stats.genpareto.fit."""
    rng = np.random.default_rng(999)
    samples = [
        stats.genpareto.rvs(0.25, loc=0.0, scale=0.015, size=250, random_state=rng)
        for _ in range(30)
    ]

    t0 = time.perf_counter()
    for s in samples:
        xi, beta, conv = rust_accel.fit_gpd_mle(s)
        assert conv is True and beta > 0.0 and math.isfinite(xi)
    rust_elapsed = time.perf_counter() - t0

    t1 = time.perf_counter()
    for s in samples:
        c_est, _loc_est, scale_est = stats.genpareto.fit(s, floc=0.0)
        assert math.isfinite(c_est) and scale_est > 0.0
    scipy_elapsed = time.perf_counter() - t1

    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert rust_elapsed < scipy_elapsed, (
            f"Expected Rust ({rust_elapsed:.4f}s) < SciPy ({scipy_elapsed:.4f}s)"
        )
