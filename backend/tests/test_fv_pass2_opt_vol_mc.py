"""Regression tests for T-05 (FV pass 2):
1. monte_carlo_service._simulate_bootstrap negative wealth floor
2. monte_carlo_service.simulate_real_post_tax_goal inflation_pct <= -100 guard
3. volatility_service.calculate_ewma_volatility decay validation
4. volatility_service.forecast_garch_volatility non-stationary persistence >= 1.0 fallback
5. volatility_service.calculate_volatility_cone windows ordering
6. optimization_service._black_litterman_posterior tau validation
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from app.services.monte_carlo_service import (
    _simulate_bootstrap,
    simulate_real_post_tax_goal,
)
from app.services.optimization_service import _black_litterman_posterior
from app.services.volatility_service import VolatilityService, clear_garch_cache


def test_simulate_bootstrap_floors_negative_wealth_at_zero() -> None:
    """Returns below -100% must never produce negative wealth paths."""
    rng = np.random.default_rng(42)
    # All returns < -1.0 guarantee (1 + r) < 0 on every step
    crash_returns = np.full(100, -1.5, dtype=float)
    paths = _simulate_bootstrap(
        crash_returns,
        initial_value=100_000.0,
        horizon_years=0.25,
        num_paths=10,
        rng=rng,
    )
    assert paths.shape[0] == 10
    assert np.all(np.isfinite(paths))
    assert np.all(paths >= 0.0)
    assert np.all(paths[:, 1:] == 0.0)


@pytest.mark.parametrize("bad_inflation", [-100.0, -120.0, float("nan"), float("inf"), float("-inf")])
def test_simulate_real_post_tax_goal_rejects_invalid_inflation(bad_inflation: float) -> None:
    """inflation_pct <= -100 or non-finite must raise ValueError."""
    with pytest.raises(ValueError, match="inflation_pct"):
        simulate_real_post_tax_goal(
            initial_corpus_inr=500_000.0,
            monthly_sip_inr=10_000.0,
            horizon_years=5,
            target_goal_today_inr=1_000_000.0,
            inflation_pct=bad_inflation,
            n_simulations=50,
            seed=7,
        )


@pytest.mark.parametrize("bad_decay", [-0.5, 0.0, 1.0, 1.5, 1e10, float("nan"), float("inf"), float("-inf")])
def test_calculate_ewma_volatility_rejects_invalid_decay(bad_decay: float) -> None:
    """decay must be finite and strictly inside (0, 1)."""
    returns = np.array([0.01, -0.02, 0.015, -0.005, 0.008])
    with pytest.raises(ValueError, match="decay"):
        VolatilityService.calculate_ewma_volatility(returns, decay=bad_decay)


def test_forecast_garch_volatility_falls_back_on_non_stationary_persistence() -> None:
    """When fitted persistence >= 1.0, fall back to EWMA instead of explosive forecast."""
    clear_garch_cache()
    rng = np.random.default_rng(123)
    returns = rng.normal(0.0, 0.012, size=300)

    fake_forecast = SimpleNamespace(
        variance=pd.DataFrame(np.full((1, 21), 1.44))
    )
    fake_res = SimpleNamespace(
        convergence_flag=0,
        params={
            "omega": 0.01,
            "alpha[1]": 0.10,
            "gamma[1]": 0.02,
            "beta[1]": 0.890000012,  # persistence = 0.10 + 0.01 + 0.890000012 = 1.000000012
        },
        forecast=lambda **kwargs: fake_forecast,
    )

    with patch("app.services.volatility_service.arch_model") as mock_arch:
        mock_arch.return_value.fit.return_value = fake_res
        res = VolatilityService.forecast_garch_volatility(
            returns, horizon=21, vol_model="gjr_garch", dist="normal"
        )

    assert res["model"] == "EWMA"
    assert res["horizon"] is None
    assert res["params"]["fallback"] is True
    assert "non-stationary" in res["params"]["error"].lower()


def test_calculate_volatility_cone_sorts_windows_for_benchmark_fallback() -> None:
    """Caller-supplied unsorted windows without 21 must benchmark against shortest window."""
    rng = np.random.default_rng(99)
    idx = pd.bdate_range("2023-01-01", periods=300)
    returns = pd.Series(rng.normal(0.0004, 0.01, len(idx)), index=idx)

    cone_unsorted = VolatilityService.calculate_volatility_cone(
        returns, windows=[63, 10, 30], forecast_model="EWMA"
    )
    cone_sorted = VolatilityService.calculate_volatility_cone(
        returns, windows=[10, 30, 63], forecast_model="EWMA"
    )

    assert [w["window_days"] for w in cone_unsorted["windows"]] == [10, 30, 63]
    assert cone_unsorted["current_forecast"]["ranked_against_window_days"] == 10
    assert cone_unsorted["current_forecast"]["valuation"] == cone_sorted["current_forecast"]["valuation"]
    assert (
        cone_unsorted["current_forecast"]["percentile_rank"]
        == cone_sorted["current_forecast"]["percentile_rank"]
    )


@pytest.mark.parametrize("bad_tau", [-0.05, -1.0, float("nan"), float("inf"), float("-inf")])
def test_black_litterman_posterior_rejects_invalid_tau(bad_tau: float) -> None:
    """_black_litterman_posterior must reject negative or non-finite tau."""
    cov_ann = np.array([[0.04, 0.01], [0.01, 0.09]], dtype=float)
    pi = np.array([0.08, 0.10], dtype=float)
    P = np.array([[1.0, 0.0]], dtype=float)
    Q = np.array([0.12], dtype=float)

    with pytest.raises(ValueError, match="tau"):
        _black_litterman_posterior(cov_ann, pi, P, Q, tau=bad_tau)
