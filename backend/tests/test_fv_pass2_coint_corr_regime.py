"""Pass 2 regression tests for T-06: cointegration, correlation, and regime math edge cases."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.cointegration_service import (
    MIN_STATIONARITY_OBSERVATIONS,
    STATIONARITY_UNDETERMINED,
    assess_leg_stationarity,
    benjamini_hochberg_threshold,
    bonferroni_threshold,
    compute_ou_parameters,
)
from app.services.correlation_service import compute_rolling_avg_correlation
from app.services.regime_service import classify


class TestCointegrationEdgeCases:
    def test_ou_parameters_do_not_collapse_tiny_theta_to_zero_with_finite_half_life(self, monkeypatch):
        """A tiny positive theta that rounds to 0.0 at 6dp must return (None, None)."""
        z = np.linspace(1.0, 10.0, 50)
        # gamma = -4e-7 -> theta = -log(1 - 4e-7) ~= 4e-7 -> round(theta, 6) == 0.0
        monkeypatch.setattr(np, "polyfit", lambda x, y, deg: (np.float64(-4e-7), np.float64(0.0)))
        theta, half_life = compute_ou_parameters(z)
        assert (theta, half_life) == (None, None)

    def test_assess_leg_stationarity_filters_non_finite_before_floor(self):
        """NaN/Inf entries must not inflate observation count past MIN_STATIONARITY_OBSERVATIONS."""
        valid_count = MIN_STATIONARITY_OBSERVATIONS - 5
        prices = np.concatenate([
            np.linspace(100.0, 120.0, valid_count),
            np.array([np.nan, np.inf, -np.inf, np.nan, np.nan, np.nan, np.nan, np.nan]),
        ])
        assert prices.size >= MIN_STATIONARITY_OBSERVATIONS

        result = assess_leg_stationarity(prices, ticker="TEST_NAN")
        assert result["verdict"] == STATIONARITY_UNDETERMINED
        assert result["observations"] == valid_count
        assert result["adf_pvalue"] is None
        assert result["kpss_pvalue"] is None

    def test_assess_leg_stationarity_drops_non_finite_when_enough_finite_remain(self):
        """When enough finite positive observations remain, NaN/Inf must not crash ADF/KPSS."""
        rng = np.random.default_rng(42)
        valid = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, MIN_STATIONARITY_OBSERVATIONS + 20)))
        prices = np.concatenate([valid, np.array([np.nan, np.inf])])

        result = assess_leg_stationarity(prices, ticker="TEST_VALID_PLUS_NAN")
        assert result["observations"] == len(valid)
        assert result["adf_pvalue"] is not None
        assert result["kpss_pvalue"] is not None

    @pytest.mark.parametrize("alpha", [0.0, -0.05, 1.01, 2.0, float("nan"), float("inf"), float("-inf")])
    def test_bonferroni_threshold_rejects_invalid_alpha(self, alpha):
        assert bonferroni_threshold(alpha, 10) is None

    def test_bonferroni_threshold_accepts_unit_alpha(self):
        assert bonferroni_threshold(1.0, 4) == pytest.approx(0.25)

    @pytest.mark.parametrize("q", [0.0, -0.1, 1.01, 5.0, float("nan"), float("inf"), float("-inf")])
    def test_benjamini_hochberg_threshold_rejects_invalid_q(self, q):
        assert benjamini_hochberg_threshold([0.001, 0.01, 0.05], q) is None

    def test_benjamini_hochberg_threshold_accepts_unit_q(self):
        assert benjamini_hochberg_threshold([0.01, 0.02], 1.0) == pytest.approx(1.0)


class TestCorrelationEdgeCases:
    def test_rolling_avg_correlation_handles_duplicate_column_names(self):
        """Duplicate ticker columns in the pandas fallback must not crash with non-unique error."""
        rng = np.random.default_rng(7)
        idx = pd.bdate_range("2024-01-01", periods=80)
        data = rng.normal(0.0, 0.01, size=(80, 2))
        returns_df = pd.DataFrame(data, index=idx, columns=["A", "A"])

        result = compute_rolling_avg_correlation(returns_df, window_days=20)
        assert isinstance(result, pd.Series)
        assert not result.empty
        assert np.all(np.isfinite(result.to_numpy(dtype=float)))
        expected = returns_df.iloc[:, 0].rolling(window=20, min_periods=20).corr(returns_df.iloc[:, 1]).dropna()
        pd.testing.assert_series_equal(result, expected, check_names=False)


class TestRegimeEdgeCases:
    def test_classify_price_series_with_zero_close_does_not_crash(self):
        """A single 0.0 close price must not raise ValueError: Input X contains infinity."""
        rng = np.random.default_rng(123)
        idx = pd.bdate_range("2021-01-01", periods=320)
        prices = pd.Series(100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.012, 320))), index=idx)
        prices.iloc[150] = 0.0

        result = classify(prices)
        assert result is not None
        assert result["current_regime"] in {"crisis", "calm", "bull"}

    def test_classify_price_dataframe_with_zero_close_does_not_crash(self):
        """DataFrame price input with a 0.0 close must not raise ValueError."""
        rng = np.random.default_rng(123)
        idx = pd.bdate_range("2021-01-01", periods=320)
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.012, 320)))
        close[150] = 0.0
        df = pd.DataFrame({"close": close}, index=idx)

        result = classify(df)
        assert result is not None
        assert result["current_regime"] in {"crisis", "calm", "bull"}

    def test_classify_constant_price_series_returns_none(self):
        """A flat/constant price series has zero variance and must return None rather than bull."""
        idx = pd.bdate_range("2021-01-01", periods=320)
        flat = pd.Series(np.full(320, 100.0), index=idx)

        assert classify(flat) is None
