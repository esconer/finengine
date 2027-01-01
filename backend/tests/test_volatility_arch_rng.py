"""Regression tests for deterministic arch v8/v9 EGARCH simulation RNG seeding."""

from __future__ import annotations

import numpy as np
import pytest
from arch.univariate.base import ARCHModelResult

from app.services.volatility_service import VolatilityService, clear_garch_cache


def _sample_returns(seed: int = 42, size: int = 300) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_t(df=6, size=size) * 0.012


@pytest.mark.parametrize("dist", ["normal", "t"])
def test_egarch_multistep_simulation_is_deterministic_without_random_state(
    monkeypatch: pytest.MonkeyPatch, dist: str
) -> None:
    """Two uncached EGARCH forecasts with horizon > 1 must match bit-for-bit
    and pass a callable `rng` rather than `random_state=<int>` to arch."""
    returns = _sample_returns()
    recorded_kwargs: list[dict] = []
    original_forecast = ARCHModelResult.forecast

    def _spy_forecast(self, *args, **kwargs):
        recorded_kwargs.append(dict(kwargs))
        return original_forecast(self, *args, **kwargs)

    monkeypatch.setattr(ARCHModelResult, "forecast", _spy_forecast)

    clear_garch_cache()
    first = VolatilityService.forecast_garch_volatility(
        returns, horizon=5, vol_model="egarch", dist=dist
    )
    clear_garch_cache()
    second = VolatilityService.forecast_garch_volatility(
        returns, horizon=5, vol_model="egarch", dist=dist
    )

    assert len(recorded_kwargs) == 2
    for kw in recorded_kwargs:
        assert "random_state" not in kw
        assert kw.get("method") == "simulation"
        assert callable(kw.get("rng"))

    assert first["annualized_vol"] == second["annualized_vol"]
    assert first["params"]["daily_vol_1d"] == second["params"]["daily_vol_1d"]
    assert first["params"] == second["params"]
    if dist == "t":
        assert first.get("student_t_df") is not None
        assert first["student_t_df"] > 2.0
